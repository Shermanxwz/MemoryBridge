#!/usr/bin/env python3
"""Back up MemoryBridge-owned Qdrant collections through the CloudDrive2 container.

Source durability is independent
of capture health. Collection snapshots are NOT a cross-collection transaction.
Repair runs must explicitly disable cleanup and retention.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import logging
import os
import re
import resource
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextvars import ContextVar
from pathlib import Path

from memorybridge.backup_status import DEFAULT_DIR, observe_capture, publish, snapshot_evidence

QDRANT_BASE = os.getenv("MEMORYBRIDGE_BACKUP_QDRANT_URL", "http://127.0.0.1:6333").rstrip("/")
COLLECTIONS = tuple(
    item.strip()
    for item in os.getenv("MEMORYBRIDGE_BACKUP_COLLECTIONS", "memorybridge_raw,memorybridge_meta").split(",")
    if item.strip()
)
CLOUD_CONTAINER = os.getenv("MEMORYBRIDGE_BACKUP_CLOUD_CONTAINER", "archive-drive")
CLOUD_MOUNT = os.getenv("MEMORYBRIDGE_BACKUP_CLOUD_MOUNT", "/CloudDrive")
REMOTE_ROOT = os.getenv("MEMORYBRIDGE_BACKUP_REMOTE_ROOT", "/CloudDrive/memorybridge-archive")
REMOTE_KEEP = max(1, int(os.getenv("MEMORYBRIDGE_BACKUP_RETENTION", "5")))
CLOUD_WAIT_SECONDS = max(120, int(os.getenv("MEMORYBRIDGE_BACKUP_CLOUD_WAIT_SECONDS", "900")))
STAGE_DIR = Path(os.getenv("MEMORYBRIDGE_BACKUP_STAGE_DIR", "/var/lib/memorybridge-backup/staging"))
LOCK_PATH = Path(os.getenv("MEMORYBRIDGE_BACKUP_LOCK", "/run/lock/memorybridge-backup.lock"))
LOG_PATH = os.getenv("MEMORYBRIDGE_BACKUP_LOG", "/var/log/memorybridge-backup.log")
STATUS_DIR = Path(os.getenv("MEMORYBRIDGE_BACKUP_STATUS_DIR", str(DEFAULT_DIR)))
SPOOL_DIR = Path(os.getenv("MEMORYBRIDGE_BACKUP_SPOOL_DIR", str(Path.home() / ".memorybridge/spool")))
UPLOAD_TIMEOUT = max(1, int(os.getenv("MEMORYBRIDGE_BACKUP_UPLOAD_TIMEOUT", "7200")))
DOWNLOAD_TIMEOUT = max(1, int(os.getenv("MEMORYBRIDGE_BACKUP_DOWNLOAD_TIMEOUT", "7200")))
# Preserve scheduled behavior. Repair wrappers MUST set both switches to zero.
CLEANUP_VERIFIED = os.getenv("MEMORYBRIDGE_BACKUP_CLEANUP_VERIFIED", "1") == "1"
PRUNE_REMOTE = os.getenv("MEMORYBRIDGE_BACKUP_PRUNE_REMOTE", "1") == "1"
MIN_FREE_BYTES = max(0, int(os.getenv("MEMORYBRIDGE_BACKUP_MIN_FREE_BYTES", str(256 * 1024 * 1024))))
ENCRYPTION = os.getenv("MEMORYBRIDGE_BACKUP_ENCRYPTION", "none")
AGE_IDENTITY = Path(os.getenv("MEMORYBRIDGE_BACKUP_AGE_IDENTITY", "/etc/memorybridge-recovery/identity.txt"))
CRYPTO_TIMEOUT = max(1, int(os.getenv("MEMORYBRIDGE_BACKUP_CRYPTO_TIMEOUT", "7200")))
RETENTION_TIMEOUT = max(30, min(1800, int(os.getenv("MEMORYBRIDGE_BACKUP_RETENTION_TIMEOUT", "300"))))
_RETENTION_DEADLINE: ContextVar[float | None] = ContextVar("backup_retention_deadline", default=None)
UPLOAD_SCOPE_POLICY = os.getenv("MEMORYBRIDGE_BACKUP_UPLOAD_SCOPE_POLICY", "")
UPLOAD_SCOPE_POLICY_SHA256 = os.getenv("MEMORYBRIDGE_BACKUP_UPLOAD_SCOPE_POLICY_SHA256", "")
CHUNK_SIZE = 8 * 1024 * 1024
SCOPE_RECHECK_EXIT_STATUS = 78
BEIJING = dt.timezone(dt.timedelta(hours=8), "Asia/Shanghai")
UTC = dt.UTC


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("memorybridge-cloud-backup")
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    formatter.converter = time.gmtime
    try:
        handler = logging.FileHandler(LOG_PATH)
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    except OSError:
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        logger.addHandler(stream)
    return logger


log = logging.getLogger("memorybridge-cloud-backup")


class BackupError(RuntimeError):
    pass


class BackupScopeBlocked(BackupError):
    pass


def collection_path(collection: str) -> str:
    return f"/collections/{urllib.parse.quote(collection, safe='')}"


def qdrant_json(method: str, path: str, body: object | None = None) -> object:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json"}
    api_key = os.getenv("MEMORYBRIDGE_BACKUP_QDRANT_API_KEY", "")
    if api_key:
        headers["api-key"] = api_key
    request = urllib.request.Request(QDRANT_BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            raw = response.read()
            if not raw:
                return None
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict) and parsed.get("status") not in (None, "ok"):
                raise BackupError(f"Qdrant returned an error for {method} {path}")
            return parsed
    except BackupError:
        raise
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
        raise BackupError(f"Qdrant {method} {path} failed: {exc}") from exc


def qdrant_download(collection: str, name: str, destination: Path, *, expected_size: int) -> None:
    if type(expected_size) is not int or expected_size <= 0:
        raise BackupError("snapshot download requires a positive admitted size")
    encoded_collection = urllib.parse.quote(collection, safe="")
    encoded_name = urllib.parse.quote(name, safe="")
    request = urllib.request.Request(
        f"{QDRANT_BASE}/collections/{encoded_collection}/snapshots/{encoded_name}",
        method="GET",
        headers={"api-key": os.getenv("MEMORYBRIDGE_BACKUP_QDRANT_API_KEY", "")},
    )
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT
    watchdog = None
    try:
        with urllib.request.urlopen(request, timeout=min(180, DOWNLOAD_TIMEOUT)) as response, destination.open("xb") as output:
            length = response.headers.get("Content-Length")
            if length is not None and int(length) != expected_size:
                raise BackupError("snapshot Content-Length does not match reported size")
            try:
                connection = response.fp.raw._sock
            except AttributeError as exc:
                raise BackupError("cannot enforce snapshot response deadline") from exc

            def interrupt_download() -> None:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            # Closing a buffered response from another thread can deadlock on
            # its read lock. Socket shutdown instead interrupts an active read.
            watchdog = threading.Timer(max(0, deadline - time.monotonic()), interrupt_download)
            watchdog.daemon = True
            watchdog.start()
            received = 0
            while True:
                if time.monotonic() >= deadline:
                    raise BackupError("snapshot download exceeded total deadline")
                # Never write beyond the admitted size, even with an unbounded
                # or malformed streaming response. One extra byte detects excess.
                connection.settimeout(max(0.001, min(180, deadline - time.monotonic())))
                chunk = response.read1(min(CHUNK_SIZE, expected_size - received + 1))
                if not chunk:
                    break
                if received + len(chunk) > expected_size:
                    raise BackupError("snapshot download exceeded reported size")
                output.write(chunk)
                received += len(chunk)
                # HTTPResponse can close its socket immediately after consuming
                # Content-Length. Do not touch that now-closed socket again.
                if length is not None and received == expected_size:
                    break
            if received != expected_size or time.monotonic() >= deadline:
                raise BackupError("snapshot download incomplete or exceeded deadline")
            output.flush()
            os.fsync(output.fileno())
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError) as exc:
        raise BackupError(f"snapshot download failed for {collection}/{name}: {exc}") from exc
    finally:
        if watchdog is not None:
            watchdog.cancel()
            watchdog.join(timeout=1)


def retention_time_left() -> int | None:
    deadline = _RETENTION_DEADLINE.get()
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BackupError("optional retention budget exhausted; verified backup preserved")
    return max(1, int(remaining))


def run_command(args: list[str], timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess[str]:
    remaining = retention_time_left()
    if remaining is not None:
        timeout = min(timeout, remaining + 15)
    try:
        result = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupError(f"command failed: {' '.join(args[:4])}: {exc}") from exc
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-500:]
        raise BackupError(f"command failed ({result.returncode}): {' '.join(args[:4])}: {detail}")
    return result


def cloud_mount_ready() -> bool:
    command = [
        "docker",
        "exec",
        CLOUD_CONTAINER,
        "sh",
        "-c",
        f"grep -q 'CloudFS {shlex.quote(CLOUD_MOUNT)} fuse' /proc/mounts",
    ]
    return run_command(command, timeout=20, check=False).returncode == 0


def wait_for_cloud_mount(timeout_seconds: int = CLOUD_WAIT_SECONDS) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if cloud_mount_ready():
            return
        time.sleep(5)
    raise BackupError("CloudDrive2 CloudFS mount is not ready; refusing host fallback writes")


def cloud_relative(path: str) -> str:
    prefix = CLOUD_MOUNT.rstrip("/") + "/"
    if not CLOUD_MOUNT.startswith("/") or not path.startswith(prefix) or ".." in Path(path).parts:
        raise BackupError("cloud operation outside configured mount refused")
    relative = path[len(prefix):]
    if not relative or relative.startswith("/"):
        raise BackupError("absolute or empty cloud-relative path refused")
    # Prefix even a quoted name: quoting does not stop command option parsing.
    return "./" + relative


# BusyBox timeout double-forks a watchdog. CloudDrive as PID 1 does not reap
# adopted children. For timed jobs only, let a short-lived PID namespace own
# the watchdog. Keep the namespace init alive until the timed command exits
# (timeout must not become PID 1). Mount propagation and cwd checks stay intact.
# Probe with a no-op first. Never retry a real operation on a nonzero status.
_WATCHDOG_SHELL = """\
if unshare -pf true 2>/dev/null; then
    exec unshare -pf sh -c 'sh -c "$1"; rc=$?; exit "$rc"' backup-init "$1"
fi
exec sh -c "$1"
"""


def cloud_command(command: str, *, inner_timeout: int | None = None) -> list[str]:
    # Pin cwd on the actual FUSE superblock before resolving any relative file.
    # A lazy unmount cannot redirect these operations to the host fallback dir.
    # 0x65735546 is Linux FUSE_SUPER_MAGIC. stat is already a job dependency.
    pinned = (f"cd {shlex.quote(CLOUD_MOUNT)} && "
              'test "$(stat -f -c %t .)" = "65735546" && ' + command)
    remaining = retention_time_left()
    if inner_timeout is not None:
        if type(inner_timeout) is not int or inner_timeout <= 0:
            raise ValueError("positive in-container timeout required")
        remaining = min(remaining, inner_timeout) if remaining is not None else inner_timeout
    if remaining is not None:
        # The timeout lives INSIDE the container too: killing a Docker client
        # alone does not reliably stop its remote checksum/read subprocess.
        pinned = f"timeout -k 5 {remaining} sh -c {shlex.quote(pinned)}"
        return ["docker", "exec", CLOUD_CONTAINER, "sh", "-c", _WATCHDOG_SHELL, "backup-watchdog", pinned]
    return ["docker", "exec", CLOUD_CONTAINER, "sh", "-c", pinned]


def require_cloud_mount() -> None:
    if not cloud_mount_ready():
        raise BackupError("CloudFS mount disappeared; publication/cleanup refused")


def ensure_remote_dir(remote_dir: str) -> None:
    wait_for_cloud_mount()
    quoted = shlex.quote(cloud_relative(remote_dir))
    result = run_command(cloud_command(f"test -d {quoted}"), check=False)
    if result.returncode != 0:
        run_command(cloud_command(f"mkdir -p {quoted}"), timeout=120)
        run_command(cloud_command(f"test -d {quoted}"), timeout=20)


def cloud_sha256(remote_path: str) -> str:
    result = run_command(cloud_command(f"sha256sum {shlex.quote(cloud_relative(remote_path))}"), timeout=7200)
    fields = result.stdout.strip().split()
    if not fields or not re.fullmatch(r"[0-9a-fA-F]{64}", fields[0]):
        raise BackupError(f"invalid CloudDrive2 checksum response for {remote_path}")
    return fields[0].lower()


def cloud_remove(remote_path: str) -> bool:
    result = run_command(cloud_command(f"rm -f {shlex.quote(cloud_relative(remote_path))}"),
                         timeout=120, check=False)
    return result.returncode == 0


def cloud_move(source: str, target: str, *, replace: bool = True) -> None:
    source, target = cloud_relative(source), cloud_relative(target)
    if replace:
        run_command(cloud_command(f"mv -f {shlex.quote(source)} {shlex.quote(target)}"), timeout=120)
    else:
        # mv -n can exit successfully without moving. Check the source afterward
        # and preserve it on collision rather than replacing an older generation.
        command = (f"mv -n {shlex.quote(source)} {shlex.quote(target)} && "
                   f"test ! -e {shlex.quote(source)}")
        run_command(cloud_command(command), timeout=120)


def upload_file(local_path: Path, remote_path: str) -> None:
    """Bound the entire upload, including input, without Python pipe deadlocks."""
    quoted = shlex.quote(cloud_relative(remote_path))
    try:
        with local_path.open("rb") as source:
            command = cloud_command(f"cat > {quoted}")
            command.insert(2, "-i")
            result = subprocess.run(
                command,
                stdin=source, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=UPLOAD_TIMEOUT, check=False,
            )
        if result.returncode != 0:
            raise BackupError(f"CloudDrive2 upload failed ({result.returncode}): {remote_path}")
    except subprocess.TimeoutExpired as exc:
        # subprocess.run kills/reaps the local docker client. A remote exec can
        # outlive it, so only its unique uncommitted .part may still be written.
        raise BackupError(f"CloudDrive2 upload timed out; uncommitted partial retained: {remote_path}") from exc
    except OSError as exc:
        raise BackupError(f"CloudDrive2 upload failed: {remote_path}: {exc}") from exc


def publish_file(local_path: Path, remote_path: str, checksum: str, *, replace: bool = False) -> None:
    """Verify unique staging before publication, then verify the final path."""
    partial = f"{remote_path}.{uuid.uuid4().hex}.part"
    upload_file(local_path, partial)
    if cloud_sha256(partial) != checksum:
        raise BackupError(f"remote staging checksum mismatch: {remote_path}")
    cloud_move(partial, remote_path, replace=replace)
    if cloud_sha256(remote_path) != checksum:
        raise BackupError(f"remote published checksum mismatch: {remote_path}")
    require_cloud_mount()


def stage_bytes(data: bytes) -> Path:
    STAGE_DIR.mkdir(parents=True, exist_ok=True)
    STAGE_DIR.chmod(0o700)
    with tempfile.NamedTemporaryFile(prefix="memorybridge-meta-", dir=STAGE_DIR, delete=False) as temporary:
        temporary.write(data)
        temporary.flush()
        os.fsync(temporary.fileno())
        return Path(temporary.name)


def upload_bytes(data: bytes, remote_path: str) -> None:
    """Legacy raw upload API, also imported by the separate service-assets job."""
    local_path = stage_bytes(data)
    upload_file(local_path, remote_path)
    if CLEANUP_VERIFIED:
        local_path.unlink(missing_ok=True)


def publish_bytes(data: bytes, remote_path: str, *, replace: bool = False) -> Path:
    local_path = stage_bytes(data)
    publish_file(local_path, remote_path, hashlib.sha256(data).hexdigest(), replace=replace)
    return local_path


def check_staging_capacity(required_bytes: int = 0) -> None:
    free = shutil.disk_usage(STAGE_DIR).free
    if free < required_bytes + MIN_FREE_BYTES:
        raise BackupError(f"insufficient staging space: free={free} required={required_bytes} "
                          f"reserve={MIN_FREE_BYTES}; preserved evidence must be reviewed, not auto-deleted")


def sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        while True:
            chunk = source.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def age_recipient() -> str | None:
    """Derive a public recipient locally; never read/log/upload identity bytes."""
    if ENCRYPTION == "none":
        return None
    if ENCRYPTION != "age":
        raise BackupError("unsupported backup encryption mode; refusing plaintext fallback")
    try:
        result = subprocess.run(["age-keygen", "-y", str(AGE_IDENTITY)],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupError("age public recipient derivation failed") from exc
    recipient = result.stdout.strip()
    if result.returncode != 0 or not re.fullmatch(r"age1[0-9a-z]{58}", recipient):
        raise BackupError("age identity unavailable or public recipient invalid")
    return recipient


def prepare_upload_scope(collection: str) -> Path | None:
    # Production raw contains full transcripts. This protection is an invariant
    # of the collection, never an opt-in that disappears with its environment.
    if collection != "memorybridge_raw":
        return None
    if not UPLOAD_SCOPE_POLICY or not UPLOAD_SCOPE_POLICY_SHA256:
        raise BackupScopeBlocked("protected raw upload requires a pinned scope policy")
    if ENCRYPTION != "age":
        raise BackupScopeBlocked("approved transcript upload scope requires age encryption")
    from memorybridge.upload_scope import read_policy
    policy = Path(UPLOAD_SCOPE_POLICY)
    try:
        read_policy(policy, UPLOAD_SCOPE_POLICY_SHA256)
    except Exception as exc:
        raise BackupScopeBlocked("upload scope policy unavailable or changed") from exc
    return policy


def verify_upload_scope(snapshot: Path, collection: str, policy: Path | None,
                        expected_sha256: str) -> dict | None:
    if policy is None:
        if collection == "memorybridge_raw":
            raise BackupScopeBlocked("protected raw snapshot cannot bypass upload scope verification")
        return
    try:
        from memorybridge.snapshot_scope import verify_snapshot_scope
        result = verify_snapshot_scope(snapshot, collection, policy, UPLOAD_SCOPE_POLICY_SHA256,
                                       STAGE_DIR / ("scope-evidence-" + uuid.uuid4().hex))
        if (not isinstance(result, dict) or result.get("ok") is not True
                or result.get("snapshot_sha256") != expected_sha256
                or result.get("policy_sha256") != UPLOAD_SCOPE_POLICY_SHA256):
            raise BackupScopeBlocked("snapshot upload scope is not verified")
        return {"check_passed": True, "snapshot_sha256": expected_sha256,
                "policy_sha256": UPLOAD_SCOPE_POLICY_SHA256,
                "verification_scope": "isolated_snapshot_allowlist"}
    except Exception as exc:
        raise BackupScopeBlocked("snapshot upload scope blocked; local snapshot preserved") from exc


def bounded_file_command(command: list[str], destination: Path, *, limit: int, timeout: int) -> None:
    """Bound child output on disk and wall-clock, keeping failed evidence private."""
    def file_limit() -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    try:
        with destination.open("xb") as output:
            os.fchmod(output.fileno(), 0o600)
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=output,
                                    stderr=subprocess.DEVNULL, timeout=timeout,
                                    check=False, preexec_fn=file_limit)
            output.flush()
            os.fsync(output.fileno())
        if result.returncode != 0:
            raise BackupError("bounded backup transformation/readback failed; evidence retained")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupError("bounded backup transformation/readback failed; evidence retained") from exc


def encrypt_snapshot(source: Path, recipient: str, size: int) -> Path:
    # age framing overhead is bounded below by admission, not guessed exactness.
    # A conservative extra 1 MiB + 1% covers ordinary age framing; excess fails.
    limit = size + size // 100 + 1024 * 1024
    check_staging_capacity(limit * 2 + size)
    destination = source.with_name(source.name + ".age")
    bounded_file_command(["age", "-r", recipient, str(source)], destination,
                         limit=limit, timeout=CRYPTO_TIMEOUT)
    if destination.stat().st_size <= 0:
        raise BackupError("empty age ciphertext")
    return destination


def verify_encrypted_readback(remote_path: str, checksum: str, size: int,
                              plaintext_sha256: str, plaintext_size: int) -> list[Path]:
    """Verify mounted ciphertext, then decrypt those exact fetched bytes locally."""
    check_staging_capacity(size + plaintext_size + 2)
    fetched = STAGE_DIR / ("age-readback-" + uuid.uuid4().hex)
    command = cloud_command(f"head -c {size + 1} {shlex.quote(cloud_relative(remote_path))}")
    bounded_file_command(command, fetched, limit=size + 1, timeout=DOWNLOAD_TIMEOUT)
    if sha256_file(fetched) != (checksum, size):
        raise BackupError("encrypted mounted readback checksum/size mismatch")
    restored = fetched.with_name(fetched.name + ".decrypted")
    bounded_file_command(["age", "-d", "-i", str(AGE_IDENTITY), str(fetched)], restored,
                         limit=plaintext_size + 1, timeout=CRYPTO_TIMEOUT)
    if sha256_file(restored) != (plaintext_sha256, plaintext_size):
        raise BackupError("decrypted mounted snapshot checksum/size mismatch")
    require_cloud_mount()
    return [fetched, restored]


def parse_utc(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def remote_dir(collection: str) -> str:
    safe = Path(collection).name
    if safe != collection or not safe or safe in {".", ".."}:
        raise BackupError(f"invalid collection name: {collection!r}")
    return f"{REMOTE_ROOT.rstrip('/')}/{safe}"


def cloud_read_json(path: str) -> tuple[dict, str]:
    """Bound metadata reads; return a digest for a pre-deletion stability check."""
    output = run_command(cloud_command(f"head -c 65537 {shlex.quote(cloud_relative(path))}")).stdout
    raw = output.encode("utf-8")
    if len(raw) > 65536:
        raise BackupError("oversized remote metadata; retention refused")
    try:
        value = json.loads(output)
    except (ValueError, TypeError) as exc:
        raise BackupError("invalid remote metadata; retention refused") from exc
    if not isinstance(value, dict):
        raise BackupError("non-object remote metadata; retention refused")
    return value, hashlib.sha256(raw).hexdigest()


def list_complete_set_paths() -> list[str]:
    directory = cloud_relative(REMOTE_ROOT.rstrip("/") + "/sets")
    command = (f"for f in {shlex.quote(directory)}/*.json; do "
               '[ -e "$f" ] || continue; printf "%s\\n" "$f"; done | head -n 2049')
    output = run_command(cloud_command(command), timeout=120).stdout
    paths = [CLOUD_MOUNT.rstrip("/") + "/" + path.removeprefix("./") for path in output.splitlines()]
    if len(paths) > 2048 or len(set(paths)) != len(paths):
        raise BackupError("unbounded or duplicate backup-set listing; retention refused")
    return paths


def prune_complete_sets(current_set_path: str) -> list[str]:
    """Keep N complete sets; never touch legacy/orphan snapshots or live parts.

    All manifests are validated before mutation. Retained payloads and sidecars
    are read-back checked. Validation failure leaves all evidence intact. Expired set
    manifests are removed first; failure/crash can leave harmless orphan bytes,
    never a deleted component referenced by a surviving valid complete set.
    """
    paths = list_complete_set_paths()
    if current_set_path not in paths:
        raise BackupError("current complete set missing; retention refused")
    set_dir = REMOTE_ROOT.rstrip("/") + "/sets/"
    sets: dict[str, dict] = {}
    digests: dict[str, str] = {}
    components: dict[str, tuple[str, str]] = {}
    expected_collections = set(COLLECTIONS)
    for path in paths:
        filename = path.removeprefix(set_dir)
        if (not path.startswith(set_dir)
                or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}\.json", filename)):
            raise BackupError("unsafe or unknown set manifest; retention refused")
        value, digests[path] = cloud_read_json(path)
        entries, links = value.get("collections"), value.get("collection_manifests")
        if (value.get("schema") != 1 or value.get("run_id") != filename[:-5]
                or value.get("cross_collection_atomic") is not False
                or not isinstance(entries, dict) or set(entries) != expected_collections
                or not isinstance(links, dict) or set(links) != expected_collections):
            raise BackupError("incomplete or different-scope set manifest; retention refused")
        references: set[str] = set()
        stamps = []
        for collection, item in entries.items():
            if not isinstance(item, dict) or item.get("checksum_verified") is not True:
                raise BackupError("unverified set component; retention refused")
            name = item.get("snapshot")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.snapshot", name):
                raise BackupError("unsafe set component; retention refused")
            artifact = item.get("artifact", name)
            if artifact not in (name, name + ".age"):
                raise BackupError("unsafe set artifact; retention refused")
            snapshot_path = f"{remote_dir(collection)}/{artifact}"
            manifest_path = snapshot_path + ".json"
            if links[collection] != manifest_path:
                raise BackupError("unexpected component manifest path; retention refused")
            manifest, digest = cloud_read_json(manifest_path)
            if (manifest.get("schema") not in (2, 3)
                    or not isinstance(manifest.get("run_id"), str)
                    or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}", manifest["run_id"])
                    or manifest.get("scope") != "durable_source_collection_only"
                    or manifest.get("cross_collection_atomic") is not False):
                raise BackupError("legacy or unowned component manifest; retention refused")
            if manifest_path in digests and digests[manifest_path] != digest:
                raise BackupError("component changed during retention scan")
            digests[manifest_path] = digest
            try:
                verified = snapshot_evidence(manifest, collection)
            except (ValueError, TypeError, KeyError) as exc:
                raise BackupError("invalid component verification evidence; retention refused") from exc
            if (manifest.get("remote_path") != snapshot_path
                    or any(item.get(key) != verified.get(key)
                           for key in ("snapshot", "sha256", "bytes", "verified_at", "artifact",
                                       "artifact_sha256", "artifact_bytes", "encryption",
                                       "decrypted_readback_verified", "upload_scope"))):
                raise BackupError("set/component evidence mismatch; retention refused")
            identity = (verified.get("artifact_sha256", verified["sha256"]), artifact)
            if snapshot_path in components and components[snapshot_path] != identity:
                raise BackupError("conflicting shared component; retention refused")
            components[snapshot_path] = identity
            references.add(snapshot_path)
            stamps.append(dt.datetime.fromisoformat(verified["verified_at"].replace("Z", "+00:00")))
        sets[path] = {"references": references, "order": (max(stamps), value["run_id"])}
    # Always keep this verified current set, even after a wall-clock correction.
    others = sorted((p for p in paths if p != current_set_path), key=lambda p: sets[p]["order"], reverse=True)
    retained = {current_set_path, *others[:max(0, REMOTE_KEEP - 1)]}
    expired = set(paths) - retained
    latest_path = REMOTE_ROOT.rstrip("/") + "/latest-set.json"
    _latest, latest_digest = cloud_read_json(latest_path)
    if latest_digest != digests[current_set_path]:
        raise BackupError("latest set changed or does not match current set; retention refused")
    if not expired:
        return []  # Transition: no historical payload pruning before N new sets.
    protected = set().union(*(sets[path]["references"] for path in retained))
    for path in protected:
        checksum, name = components[path]
        expected_sidecar = hashlib.sha256(f"{checksum}  {name}\n".encode()).hexdigest()
        if cloud_sha256(path) != checksum or cloud_sha256(path + ".sha256") != expected_sidecar:
            raise BackupError("retained set payload/sidecar unverified; retention refused")
    # Revalidate all evidence immediately before deleting anything. The job-wide
    # flock excludes concurrent backup writers on this configured host.
    for path, expected in {**digests, latest_path: latest_digest}.items():
        if cloud_sha256(path) != expected:
            raise BackupError("backup evidence changed; retention refused")
    require_cloud_mount()
    removed_sets: list[str] = []
    survivors = set(retained)
    for path in sorted(expired):
        if cloud_remove(path):
            removed_sets.append(path)
        else:
            survivors.add(path)
            log.warning("retention could not remove expired set; its components remain protected")
    protected = set().union(*(sets[path]["references"] for path in survivors))
    candidates = set().union(*(sets[path]["references"] for path in removed_sets)) - protected if removed_sets else set()
    for path in sorted(candidates):
        if cloud_remove(path):
            cloud_remove(path + ".sha256")
            cloud_remove(path + ".json")
        else:
            log.warning("expired component retained after cleanup failure")
    return removed_sets


def prune_remote_snapshots(collection: str, *, protected: set[str] | None = None) -> list[str]:
    """Compatibility shim: independent per-collection deletion is no longer safe."""
    log.warning("legacy per-collection pruning disabled; use verified complete-set retention")
    return []


def backup_collection(collection: str, *, run_id: str | None = None) -> dict[str, object]:
    # Fail before creating a Qdrant snapshot or uploading anything if the
    # requested encryption cannot be performed. Never downgrade to plaintext.
    scope_policy = prepare_upload_scope(collection)
    recipient = age_recipient()
    collection_url = collection_path(collection)
    directory = remote_dir(collection)
    ensure_remote_dir(directory)
    listed = qdrant_json("GET", f"{collection_url}/snapshots")
    snapshots = listed.get("result", []) if isinstance(listed, dict) else []
    if not isinstance(snapshots, list):
        raise BackupError(f"invalid snapshot listing for {collection}")

    estimate = max((row.get("size", 0) for row in snapshots
                    if isinstance(row, dict) and type(row.get("size")) is int), default=0)
    check_staging_capacity(estimate)
    created = qdrant_json("POST", f"{collection_url}/snapshots?wait=true")
    result = created.get("result", {}) if isinstance(created, dict) else {}
    if not isinstance(result, dict):
        raise BackupError(f"Qdrant did not return snapshot metadata for {collection}")
    snapshot_name = result.get("name")
    if (not isinstance(snapshot_name, str) or Path(snapshot_name).name != snapshot_name
            or not re.fullmatch(r"[A-Za-z0-9_.-]+\.snapshot", snapshot_name)):
        raise BackupError(f"Qdrant returned an unsafe snapshot name for {collection}")
    if any(isinstance(row, dict) and row.get("name") == snapshot_name for row in snapshots):
        raise BackupError(f"new snapshot name unexpectedly collides for {collection}: {snapshot_name}")
    expected_checksum, expected_size = result.get("checksum"), result.get("size")
    if (not isinstance(expected_checksum, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_checksum)
            or type(expected_size) is not int or expected_size <= 0):
        raise BackupError(f"Qdrant snapshot lacks verifiable checksum/size for {collection}")
    expected_checksum = expected_checksum.lower()
    check_staging_capacity(expected_size)

    # Never overwrite an earlier failed staging artifact on retry.
    local_snapshot = STAGE_DIR / f"{collection}--{snapshot_name}--{uuid.uuid4().hex}"
    qdrant_download(collection, snapshot_name, local_snapshot, expected_size=expected_size)
    actual_checksum, actual_size = sha256_file(local_snapshot)
    if actual_checksum != expected_checksum or actual_size != expected_size:
        raise BackupError(f"Qdrant snapshot download checksum/size mismatch for {collection}/{snapshot_name}")

    # The exact immutable snapshot, not merely live pre/post counts, must be in
    # the pinned authorization scope before any source bytes can leave this host.
    scope_proof = verify_upload_scope(local_snapshot, collection, scope_policy, actual_checksum)
    if scope_policy is not None and sha256_file(local_snapshot) != (actual_checksum, actual_size):
        raise BackupScopeBlocked("snapshot changed during upload scope verification")

    local_artifact = encrypt_snapshot(local_snapshot, recipient, actual_size) if recipient else local_snapshot
    artifact_name = snapshot_name + ".age" if recipient else snapshot_name
    artifact_checksum, artifact_size = sha256_file(local_artifact)
    remote_path = f"{directory}/{artifact_name}"
    publish_file(local_artifact, remote_path, artifact_checksum)
    readback_files = (verify_encrypted_readback(remote_path, artifact_checksum, artifact_size,
                                              actual_checksum, actual_size) if recipient else [])
    created_at = result.get("creation_time")
    created_utc = parse_utc(created_at if isinstance(created_at, str) else None)
    manifest = {
        "schema": 3 if recipient else 2,
        "run_id": run_id,
        "collection": collection,
        "snapshot_name": snapshot_name,
        "qdrant_creation_time_utc": created_at,
        "qdrant_creation_time_beijing": created_utc.astimezone(BEIJING).isoformat() if created_utc else None,
        "qdrant_reported_size": expected_size,
        "actual_size": actual_size,
        "qdrant_checksum": expected_checksum,
        "download_sha256": actual_checksum,
        "clouddrive2_sha256": artifact_checksum,
        "remote_path": remote_path,
        "verified_at_beijing": dt.datetime.now(UTC).astimezone(BEIJING).isoformat(),
        "scope": "durable_source_collection_only",
        "capture_complete": False,
        "unresolved_queue_protected": False,
        "cross_collection_atomic": False,
        "verification_scope": "mounted-readback-only",
        "provider_persistence_verified": False,
    }
    if recipient:
        manifest.update({
            "artifact_name": artifact_name, "artifact_sha256": artifact_checksum,
            "artifact_size": artifact_size,
            "encryption": {"format": "age", "readback_decrypted": True,
                           "recipient_fingerprint": hashlib.sha256(recipient.encode()).hexdigest(),
                           "plaintext_sha256": actual_checksum, "plaintext_size": actual_size},
        })
    if scope_proof is not None:
        manifest["upload_scope"] = scope_proof
    # Validate before publishing any success pointer or deleting source artifacts.
    evidence = snapshot_evidence(manifest, collection)
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    sidecar = f"{artifact_checksum}  {artifact_name}\n".encode()
    local_metadata = [
        publish_bytes(sidecar, remote_path + ".sha256"),
        publish_bytes(manifest_bytes, remote_path + ".json"),
        publish_bytes(manifest_bytes, f"{directory}/latest.json", replace=True),
    ]
    log.info("SOURCE_VERIFIED collection=%s snapshot=%s size=%d sha256=%s remote=%s capture_complete=false",
             collection, snapshot_name, actual_size, actual_checksum, remote_path)
    return {"collection": collection, "snapshot": snapshot_name, "size": actual_size,
            "sha256": actual_checksum, "remote_path": remote_path,
            "manifest_path": remote_path + ".json", "evidence": evidence,
            "local_files": list(dict.fromkeys([local_snapshot, local_artifact, *readback_files, *local_metadata]))}


def cleanup_completed_set(results: list[dict], local_set_files: list[Path], current_set_path: str) -> dict:
    """Never called until every component and the complete set have verified."""
    require_cloud_mount()
    maintenance = {"local_cleanup": "complete" if CLEANUP_VERIFIED else "disabled",
                   "remote_retention": "disabled", "retention_budget_seconds": RETENTION_TIMEOUT}
    for result in results:
        collection, name = result["collection"], result["snapshot"]
        if CLEANUP_VERIFIED:
            try:
                url = collection_path(collection)
                deleted = qdrant_json("DELETE", f"{url}/snapshots/{urllib.parse.quote(name, safe='')}?wait=true")
                if not (isinstance(deleted, dict) and deleted.get("result") is True):
                    raise BackupError("Qdrant cleanup unconfirmed")
                remaining = qdrant_json("GET", f"{url}/snapshots")
                rows = remaining.get("result") if isinstance(remaining, dict) else None
                if not isinstance(rows, list) or any(row.get("name") == name for row in rows if isinstance(row, dict)):
                    raise BackupError("Qdrant post-cleanup verification failed")
                for path in result["local_files"]:
                    path.unlink(missing_ok=True)
            except Exception as exc:
                maintenance["local_cleanup"] = "partial"
                log.warning("verified set retained; cleanup incomplete collection=%s error=%s", collection, exc)
    if PRUNE_REMOTE:
        token = _RETENTION_DEADLINE.set(time.monotonic() + RETENTION_TIMEOUT)
        try:
            prune_complete_sets(current_set_path)
            maintenance["remote_retention"] = "complete"
        except Exception as exc:
            maintenance.update(remote_retention="deferred", remote_retention_reason=type(exc).__name__)
            log.warning("verified set retained; coherent retention refused error=%s", exc)
        finally:
            _RETENTION_DEADLINE.reset(token)
    if CLEANUP_VERIFIED:
        for path in local_set_files:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                maintenance["local_cleanup"] = "partial"
                log.warning("verified set retained; local metadata cleanup incomplete")
    return maintenance


def failure_retry_policy(failures: dict[str, str]) -> dict:
    """Scope uncertainty dominates other failures to avoid fast evidence growth.

    The scope verifier deliberately fails closed on both known unauthorized
    contents and unavailable/unverified checks. Neither is retried every 15
    minutes. A later scheduled or manual invocation can recheck normally.
    """
    blocked = "upload_scope_blocked" in failures.values()
    return {"exit_status": SCOPE_RECHECK_EXIT_STATUS if blocked else 1,
            "automatic_retry_allowed": not blocked,
            "state": "scope_requires_review_or_recheck" if blocked else "backup_failed",
            "next_attempt": "scheduled_timer_or_manual" if blocked else "normal_service_retry"}


def main() -> int:
    setup_logging()
    if not COLLECTIONS:
        log.error("no MemoryBridge backup collections configured")
        return 1
    if len(set(COLLECTIONS)) != len(COLLECTIONS):
        log.error("duplicate backup collection configured")
        return 1
    if not REMOTE_ROOT.startswith(CLOUD_MOUNT.rstrip("/") + "/") or ".." in Path(REMOTE_ROOT).parts:
        log.error("backup destination must be inside the configured CloudFS mount")
        return 1
    STAGE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STAGE_DIR, 0o700)
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_file = LOCK_PATH.open("w")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.warning("another MemoryBridge backup is already running; exiting")
        lock_file.close()
        return 0

    succeeded = 0
    failed = 0
    evidence: dict[str, dict] = {}
    manifests: dict[str, str] = {}
    completed: list[dict] = []
    failures: dict[str, str] = {}
    run_id = dt.datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex
    capture_before = observe_capture(SPOOL_DIR)
    try:
        try:
            wait_for_cloud_mount()
        except Exception as exc:
            log.error("CloudDrive2 preflight failed: %s", exc)
            publish("memorybridge", ok=False, directory=STATUS_DIR)
            return 1
        for collection in COLLECTIONS:
            try:
                exists = qdrant_json("GET", collection_path(collection))
                if not isinstance(exists, dict) or not exists.get("result"):
                    log.error("collection=%s is missing", collection)
                    failures[collection] = "collection_missing"
                    failed += 1
                    continue
                result = backup_collection(collection, run_id=run_id)
                evidence[collection] = result["evidence"]
                manifests[collection] = result["manifest_path"]
                completed.append(result)
                succeeded += 1
            except Exception as exc:
                log.error("FAILED collection=%s error=%s", collection, exc)
                failures[collection] = "upload_scope_blocked" if isinstance(exc, BackupScopeBlocked) else "backup_failed"
                failed += 1
        if failed or succeeded != len(COLLECTIONS):
            log.error("MemoryBridge backup incomplete: succeeded=%d failed=%d", succeeded, failed)
            retry_policy = failure_retry_policy(failures)
            publish("memorybridge", ok=False, directory=STATUS_DIR,
                    evidence={"collections": evidence, "capture": observe_capture(SPOOL_DIR),
                              "failures": failures, "retry_policy": retry_policy,
                              "service_invocation_id": os.getenv("INVOCATION_ID")})
            return retry_policy["exit_status"]
        capture_after = observe_capture(SPOOL_DIR)
        # Failure at either endpoint remains visible even if another process
        # empties the queue during the upload. Neither endpoint is a barrier.
        capture = {**capture_after,
                   "check_passed": capture_before["check_passed"] and capture_after["check_passed"],
                   "before": capture_before}
        if capture_before["check_passed"] is not True:
            capture["state"] = "unresolved_at_backup_start"
        backup_set = {
            "schema": 1, "run_id": run_id, "collections": evidence,
            "collection_manifests": manifests, "capture": capture,
            "cross_collection_atomic": False, "capture_complete": False,
            "unresolved_queue_protected": False, "provider_persistence_verified": False,
            "restore": {
                "reconciliation_required": True,
                "cursor_bound_verified": False,
                "sequence_clock_is_allocation_watermark_not_commit_cursor": True,
                "ignore_saved_consumer_cursors": True,
                "rebuild_derivatives_from_full_raw_scan": True,
                "reconcile_sequence_clock_against_all_restored_raw_sequences": True,
            },
        }
        set_bytes = (json.dumps(backup_set, ensure_ascii=False, indent=2) + "\n").encode()
        set_dir = REMOTE_ROOT.rstrip("/") + "/sets"
        ensure_remote_dir(set_dir)
        set_path = f"{set_dir}/{run_id}.json"
        try:
            local_set_files = [publish_bytes(set_bytes, set_path),
                               publish_bytes(set_bytes, REMOTE_ROOT.rstrip("/") + "/latest-set.json", replace=True)]
        except Exception:
            publish("memorybridge", ok=False, directory=STATUS_DIR,
                    evidence={"collections": evidence, "capture": capture})
            raise
        publish("capture", ok=capture["check_passed"], directory=STATUS_DIR,
                evidence={"checks": {"local_queue": capture}})
        publish("memorybridge", ok=True,
                evidence={"collections": evidence, "checks": {"capture": capture},
                          "set_manifest": {"remote_path": set_path,
                                           "sha256": hashlib.sha256(set_bytes).hexdigest()},
                          "scope": "source_snapshots_only"}, directory=STATUS_DIR)
        maintenance = cleanup_completed_set(completed, local_set_files, set_path)
        publish("memorybridge", ok=True,
                evidence={"collections": evidence, "checks": {"capture": capture},
                          "set_manifest": {"remote_path": set_path,
                                           "sha256": hashlib.sha256(set_bytes).hexdigest()},
                          "scope": "source_snapshots_only", "maintenance": maintenance}, directory=STATUS_DIR)
        return 0
    except Exception as exc:
        log.error("backup set publication failed: %s", exc)
        retry_policy = failure_retry_policy(failures)
        try:
            publish("memorybridge", ok=False, directory=STATUS_DIR,
                    evidence={"collections": evidence, "capture": observe_capture(SPOOL_DIR),
                              "failures": failures, "retry_policy": retry_policy,
                              "service_invocation_id": os.getenv("INVOCATION_ID")})
        except Exception:
            log.error("failure receipt could not be published; exit_status=%d", retry_policy["exit_status"])
        # A receipt I/O failure must not convert a known scope block into a
        # fast retry loop that creates another retained snapshot each time.
        return retry_policy["exit_status"]
    finally:
        lock_file.close()


if __name__ == "__main__":
    sys.exit(main())
