#!/usr/bin/env python3
"""Encrypted service-state backup, cloud readback, and isolated recovery drill.

No secrets appear in logs/receipts. The age recovery identity is NEVER included
in the backup. Keep an independent private copy off the production server.
"""
from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

from memorybridge.backup_status import DEFAULT_DIR, now, publish
from memorybridge.service_backup_gate import HOLD_EXIT_STATUS, ServiceUploadHeld, check_upload_authorization
from memorybridge.upload_scope import MAX_POLICY_BYTES, read_policy
from memorybridge.vault import SecretVault
from scripts import memorybridge_cloud_backup as cloud

SCOPE_POLICY_FILE = "/etc/memorybridge-backup/upload-scope.json"
SCOPE_POLICY_MEMBER = "config/" + SCOPE_POLICY_FILE.lstrip("/")

CONFIG_FILES = (
    "/etc/memorybridge/server.env",
    "/etc/memorybridge/cloud-backup.env", "/etc/memorybridge/daily-summary.env",
    str(Path.home() / ".config/memorybridge.env"), SCOPE_POLICY_FILE,
    "/etc/memorybridge-backup/service-state-upload-hold.json",
    "/usr/local/sbin/memorybridge-backup-gc.py",
    "/opt/memorybridge/scripts/memorybridge_service_backup.py",
    "/opt/memorybridge/memorybridge/upload_scope.py",
)
CONTAINERS = ("memorybridge", "memorybridge-worker",
              "memorybridge-chatgpt-auth", "memorybridge-chatgpt-auth-db")


def run(args: list[str], *, input: bytes | None = None, timeout: int = 180) -> bytes:
    result = subprocess.run(args, input=input, capture_output=True, timeout=timeout)
    if result.returncode:
        # stderr may contain configuration secrets or SQL; do not disclose it.
        raise RuntimeError(f"{Path(args[0]).name} operation failed (exit {result.returncode})")
    return result.stdout


def private_file(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("recovery identity must be a regular owner-only file")


def cloud_readback(remote: str, destination: Path, expected_size: int) -> None:
    """Read inside CloudDrive's private mount namespace, with bounded I/O.

    Docker cp resolves files outside the container's private FUSE namespace.
    Pin the FUSE cwd through cloud_command instead; never expose it on the host.
    The in-container deadline also stops the read if the Docker client exits.
    """
    if type(expected_size) is not int or expected_size <= 0:
        raise ValueError("readback requires a positive expected size")
    relative = shlex.quote(cloud.cloud_relative(remote))
    command = cloud.cloud_command(f"head -c {expected_size + 1} {relative}", inner_timeout=300)
    data = run(command, timeout=310)
    if len(data) != expected_size:
        raise RuntimeError("encrypted cloud backup readback size differs")
    with destination.open("xb") as output:
        output.write(data)
    destination.chmod(0o600)


def add_bytes(archive: tarfile.TarFile, name: str, data: bytes) -> None:
    item = tarfile.TarInfo(name)
    item.size, item.mode, item.mtime = len(data), 0o600, int(time.time())
    archive.addfile(item, io.BytesIO(data))


def sqlite_snapshot(source: Path, destination: Path) -> None:
    private_file(source)
    src = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    dst = sqlite3.connect(destination)
    try:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("vault snapshot integrity check failed")
    finally:
        dst.close()
        src.close()
    destination.chmod(0o600)


def validate_vault(database: Path, key: Path) -> int:
    vault = SecretVault(db_path=database, key_path=key, acl={}, connectors={})
    try:
        aliases = [row[0] for row in vault._connection.execute("SELECT alias FROM secrets")]
        for alias in aliases:
            vault.local_read(alias)  # Authenticate/decrypt every entry, never print values.
        return len(aliases)
    finally:
        vault.close()


def postgres_counts(container: str, *, production: bool) -> list[int]:
    sql = ("SELECT count(*) FROM public.realm; SELECT count(*) FROM public.client; "
           "SELECT count(*) FROM public.user_entity;")
    if production:
        args = ["docker", "exec", container, "sh", "-c",
                'exec psql -U "$POSTGRES_USER" -d "${POSTGRES_DB:-$POSTGRES_USER}" -Atc "$1"',
                "sh", sql]
    else:
        args = ["docker", "exec", container, "psql", "-U", "postgres", "-d", "postgres", "-Atc", sql]
    return [int(line) for line in run(args).decode().splitlines()]


def restore_postgres(dump: bytes, image: str, expected: list[int]) -> None:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("restore drill requires an existing pinned image ID")
    name = "memorybridge-auth-restore-" + uuid.uuid4().hex[:12]
    container_id = None
    try:
        container_id = run([
            "docker", "run", "-d", "--pull=never", "--name", name, "--network", "none", "--memory", "384m",
            "--cpus", "0.5", "--label", "purpose=memorybridge-auth-restore",
            "--tmpfs", "/var/lib/postgresql/data:rw,size=256m",
            "-e", "POSTGRES_HOST_AUTH_METHOD=trust", image,
        ]).decode().strip()
        for _ in range(45):
            probe = subprocess.run(["docker", "exec", container_id, "pg_isready", "-U", "postgres"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            if probe.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("isolated PostgreSQL did not become ready")
        run(["docker", "exec", "-i", container_id, "pg_restore", "--exit-on-error", "--no-owner",
             "--no-privileges", "-U", "postgres", "-d", "postgres"], input=dump)
        if postgres_counts(container_id, production=False) != expected:
            raise RuntimeError("restored OAuth database counts differ from backup")
    finally:
        if container_id:
            # Only the fresh container ID returned above is ever a cleanup target.
            run(["docker", "rm", "-f", "-v", container_id])


def policy_snapshot(path: Path, expected_sha256: str) -> tuple[bytes, dict]:
    """Snapshot an already pinned policy, never learn authorization from sources."""
    allowed = read_policy(path, expected_sha256)
    with path.open("rb") as source:
        data = source.read(MAX_POLICY_BYTES + 1)
    if len(data) > MAX_POLICY_BYTES or hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ValueError("upload scope policy changed during snapshot")
    document = json.loads(data)
    evidence = {"member": SCOPE_POLICY_MEMBER, "sha256": expected_sha256,
                "bytes": len(data), "schema": document["schema"], "collection": "memorybridge_raw",
                "approved_transcript_points": len(allowed)}
    if document["schema"] == 2:
        evidence["persistent_transcript_rules"] = document["persistent_transcript_rules"]
    return data, evidence


def configured_policy_snapshot() -> tuple[bytes, dict] | None:
    configured = os.getenv("MEMORYBRIDGE_BACKUP_UPLOAD_SCOPE_POLICY", "")
    expected = os.getenv("MEMORYBRIDGE_BACKUP_UPLOAD_SCOPE_POLICY_SHA256", "")
    path = Path(SCOPE_POLICY_FILE)
    if not configured and not expected and not path.exists():
        return None  # Legacy installations without transcript upload scope.
    if configured and configured != SCOPE_POLICY_FILE:
        raise ValueError("service backup requires the fixed upload scope policy path")
    return policy_snapshot(path, expected)


def verify_scope_policy(contents: dict[str, bytes], description: dict, directory: Path) -> dict | None:
    """Check policy metadata and bytes before restoring any service credentials.

    Schema 1 archives without a policy remain readable. A policy-bearing archive
    must use schema 2 and carry the exact pinned policy, not merely its path.
    Restoring these bytes never approves additional source content.
    """
    evidence = description.get("upload_scope_policy")
    data = contents.get(SCOPE_POLICY_MEMBER)
    if evidence is None and data is None and description.get("schema") == 1:
        return None
    if description.get("schema") != 2 or not isinstance(evidence, dict) or data is None:
        raise ValueError("missing or incompatible upload scope policy evidence")
    with tempfile.TemporaryDirectory(prefix="scope-policy-", dir=directory) as temporary:
        path = Path(temporary) / "upload-scope.json"
        path.write_bytes(data)
        path.chmod(0o600)
        _data, actual = policy_snapshot(path, evidence.get("sha256", ""))
    if actual != evidence:
        raise ValueError("upload scope policy metadata differs")
    return actual


def authorized_service_scope() -> tuple[str, tuple[bytes, dict]]:
    """Held metadata blocks before source access.

    An exact release must match HEAD; an owner-recorded standing release accepts
    any committed HEAD.  Both always pin the upload-scope policy hash.
    """
    approved = check_upload_authorization()
    try:
        source_root = os.getenv("MEMORYBRIDGE_SERVICE_SOURCE_DIR", "/opt/memorybridge")
        revision = run(["git", "-C", source_root, "rev-parse", "HEAD"]).decode().strip()
        policy = configured_policy_snapshot()
        if (not re.fullmatch(r"[0-9a-f]{40}", revision) or policy is None
                or (approved["source_revision"] is not None and revision != approved["source_revision"])
                or policy[1]["sha256"] != approved["policy_sha256"]):
            raise ValueError
    except Exception:
        raise ServiceUploadHeld("approved_source_or_policy_missing_changed_or_unverifiable",
                                revision=approved["source_revision"],
                                policy_sha256=approved["policy_sha256"]) from None
    return revision, policy


def verify_captured_service_scope(revision: str, policy_sha256: str) -> None:
    current_revision, current_policy = authorized_service_scope()
    if current_revision != revision or current_policy[1]["sha256"] != policy_sha256:
        raise ServiceUploadHeld("captured_source_or_policy_no_longer_matches_approval")


def pack_state(directory: Path) -> tuple[Path, dict]:
    revision, policy = authorized_service_scope()
    vault_root = Path(os.getenv("MEMORYBRIDGE_SERVICE_VAULT_DIR", "/var/lib/memorybridge/vault"))
    database, key = directory / "vault.sqlite3", directory / "vault-master.key"
    sqlite_snapshot(vault_root / "vault.sqlite3", database)
    private_file(vault_root / "master.key")
    shutil.copyfile(vault_root / "master.key", key)
    key.chmod(0o600)
    vault_count = validate_vault(database, key)
    pg = "memorybridge-chatgpt-auth-db"
    before = postgres_counts(pg, production=True)
    dump = run(["docker", "exec", pg, "sh", "-c",
                'exec pg_dump -U "$POSTGRES_USER" -d "${POSTGRES_DB:-$POSTGRES_USER}" -Fc'])
    if postgres_counts(pg, production=True) != before:
        raise RuntimeError("OAuth identity counts changed during snapshot; retry")
    image = run(["docker", "inspect", pg, "--format", "{{.Image}}"]).decode().strip()
    description = {"schema": 1, "created_at": now(), "source_revision": revision, "vault_count": vault_count,
                   "postgres_counts": before, "postgres_image": image,
                   "postgres_sha256": hashlib.sha256(dump).hexdigest()}
    if policy is not None:
        description.update(schema=2, upload_scope_policy=policy[1])
    path = directory / "service-state.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        add_bytes(archive, "manifest.json", json.dumps(description).encode())
        add_bytes(archive, "oauth.dump", dump)
        add_bytes(archive, "vault.sqlite3", database.read_bytes())
        add_bytes(archive, "vault-master.key", key.read_bytes())
        add_bytes(archive, "containers.json", run(["docker", "inspect", *CONTAINERS]))
        source_root = os.getenv("MEMORYBRIDGE_SERVICE_SOURCE_DIR", "/opt/memorybridge")
        add_bytes(archive, "source.tar.gz", run(["git", "-C", source_root, "archive", "--format=tar.gz", revision]))
        add_bytes(archive, "source-revision.txt", (revision + "\n").encode())
        paths = [Path(value) for value in CONFIG_FILES]
        paths.extend(sorted(Path("/opt/memorybridge-chatgpt-auth").glob("*.env")))
        operator = Path("/opt/memorybridge-chatgpt-auth/operator-credentials.txt")
        if operator.exists():
            paths.append(operator)
        paths.extend(sorted(Path("/etc/systemd/system").glob("*memorybridge*.*")))
        paths.extend(sorted(Path("/etc/systemd/system").glob("memorybridge*.service.d/*.conf")))
        for config in (Path(str(Path.home() / ".config/memorybridge.env")),):
            for line in config.read_text().splitlines():
                if line.startswith("MEMORYBRIDGE_MCP_TOKEN_FILE="):
                    token_file = Path(line.split("=", 1)[1].strip().strip("\"'"))
                    if not token_file.is_absolute():
                        raise ValueError("client token file must be absolute")
                    private_file(token_file)
                    paths.append(token_file)
        if policy is not None:
            add_bytes(archive, SCOPE_POLICY_MEMBER, policy[0])
        for file in dict.fromkeys(paths):
            if str(file) == SCOPE_POLICY_FILE:
                continue  # Use only the hash-validated bytes captured above.
            if file.is_symlink() or not file.is_file():
                continue
            add_bytes(archive, "config/" + str(file).lstrip("/"), file.read_bytes())
    return path, description


def verify_archive(path: Path, directory: Path, *, postgres: bool = True) -> dict:
    # Never blindly extract a config archive into either / or a staging tree.
    with tarfile.open(path, "r:gz") as archive:
        contents = {}
        for item in archive.getmembers():
            if (not item.isfile() or Path(item.name).is_absolute() or ".." in Path(item.name).parts
                    or item.size > 128 * 1024 * 1024 or item.name in contents):
                raise ValueError("unsafe recovery archive member")
            source = archive.extractfile(item)
            assert source is not None
            contents[item.name] = source.read()
    description = json.loads(contents["manifest.json"])
    policy = verify_scope_policy(contents, description, directory)
    if hashlib.sha256(contents["oauth.dump"]).hexdigest() != description["postgres_sha256"]:
        raise ValueError("OAuth dump fingerprint mismatch")
    db, key = directory / "restored.sqlite3", directory / "restored.key"
    db.write_bytes(contents["vault.sqlite3"])
    key.write_bytes(contents["vault-master.key"])
    db.chmod(0o600)
    key.chmod(0o600)
    if validate_vault(db, key) != description["vault_count"]:
        raise ValueError("restored vault entry count mismatch")
    if postgres:
        restore_postgres(contents["oauth.dump"], description["postgres_image"], description["postgres_counts"])
    return {"vault_entries_verified": description["vault_count"],
            "oauth_restore_verified": postgres, "config_files": sum(n.startswith("config/") for n in contents),
            "upload_scope_policy_verified": policy is not None, "upload_scope_policy": policy}


def backup() -> dict:
    initial_revision, initial_policy = authorized_service_scope()
    identity = Path(os.getenv("MEMORYBRIDGE_SERVICE_BACKUP_IDENTITY", "/etc/memorybridge-recovery/identity.txt"))
    private_file(identity)
    recipient = run(["age-keygen", "-y", str(identity)]).decode().strip()
    root = cloud.REMOTE_ROOT.rstrip("/") + "/service-state"
    cloud.ensure_remote_dir(root)
    stage = Path("/var/lib/memorybridge-backup/service-staging")
    stage.mkdir(parents=True, exist_ok=True, mode=0o700)
    stage.chmod(0o700)
    with tempfile.TemporaryDirectory(prefix="run-", dir=stage) as temporary:
        folder = Path(temporary)
        plain, _description = pack_state(folder)
        encrypted = folder / "service-state.tar.gz.age"
        run(["age", "-r", recipient, "-o", str(encrypted), str(plain)])
        checksum, size = cloud.sha256_file(encrypted)
        name = "service-state-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + ".tar.gz.age"
        remote = root + "/" + name
        if (_description["source_revision"] != initial_revision
                or _description["upload_scope_policy"]["sha256"] != initial_policy[1]["sha256"]):
            raise ServiceUploadHeld("service_scope_changed_during_packing")
        verify_captured_service_scope(initial_revision, initial_policy[1]["sha256"])
        cloud.upload_file(encrypted, remote + ".part")
        cloud.cloud_move(remote + ".part", remote)
        if cloud.cloud_sha256(remote) != checksum:
            raise RuntimeError("encrypted cloud backup checksum mismatch")
        fetched = folder / "readback.age"
        cloud_readback(remote, fetched, size)
        if cloud.sha256_file(fetched) != (checksum, size):
            raise RuntimeError("encrypted cloud backup readback differs")
        recovered = folder / "readback.tar.gz"
        run(["age", "-d", "-i", str(identity), "-o", str(recovered), str(fetched)])
        if cloud.sha256_file(recovered) != cloud.sha256_file(plain):
            raise RuntimeError("age round-trip differs")
        drill = verify_archive(recovered, folder)
        manifest = {"schema": 1, "verified_at": now(), "snapshot": name, "sha256": checksum,
                    "bytes": size, "checksum_verified": True, "encrypted": "age",
                    "recovery_key_included": False, "restore_drill": drill,
                    "storage": "clouddrive-mounted-cloud"}
        cloud.upload_bytes((checksum + "  " + name + "\n").encode(), remote + ".sha256")
        encoded = (json.dumps(manifest, indent=2) + "\n").encode()
        cloud.upload_bytes(encoded, root + "/latest.json.part")
        cloud.cloud_move(root + "/latest.json.part", root + "/latest.json")
        if cloud.cloud_sha256(root + "/latest.json") != hashlib.sha256(encoded).hexdigest():
            raise RuntimeError("service backup manifest readback differs")
        names = run(["docker", "exec", cloud.CLOUD_CONTAINER, "ls", "-1", root]).decode().splitlines()
        retained = sorted((n for n in names if re.fullmatch(r"service-state-\d{8}T\d{6}Z\.tar\.gz\.age", n)),
                          reverse=True)
        for old in retained[cloud.REMOTE_KEEP:]:
            if old != name:
                cloud.cloud_remove(root + "/" + old)
                cloud.cloud_remove(root + "/" + old + ".sha256")
        return manifest


def main() -> int:
    os.umask(0o077)
    status_dir = Path(os.getenv("MEMORYBRIDGE_BACKUP_STATUS_DIR", str(DEFAULT_DIR)))
    with open("/run/lock/memorybridge-service-backup.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        try:
            evidence = backup()
            publish("service-assets", ok=True, evidence={"assets": evidence}, directory=status_dir)
            print(json.dumps({"ok": True, **evidence}))
            return 0
        except ServiceUploadHeld as exc:
            receipt_written = False
            try:
                publish("service-assets", ok=False, evidence=exc.evidence, directory=status_dir)
                receipt_written = True
            except Exception:
                pass  # A receipt I/O failure cannot turn a known hold into a retry storm.
            print(json.dumps({"ok": False, "error_type": type(exc).__name__,
                              "receipt_written": receipt_written, **exc.evidence}))
            return HOLD_EXIT_STATUS
        except Exception as exc:
            publish("service-assets", ok=False, directory=status_dir)
            print(json.dumps({"ok": False, "error_type": type(exc).__name__}))
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
