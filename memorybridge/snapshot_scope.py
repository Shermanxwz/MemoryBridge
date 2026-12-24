"""Verify the actual local raw snapshot against a pinned upload policy before upload.

Only a fresh, resource-bounded, network-none Qdrant is started. Source text and
credentials are never returned. Failed snapshots and private evidence remain.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import uuid
from pathlib import Path

from .upload_scope import read_policy

QDRANT_IMAGE = "sha256:75eab8c4ba42096724fdcfde8b4de0b5713d529dde32f285a1f86fdcb2c9e50c"
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024 * 1024
STARTUP_SECONDS = 45
CHECK_SECONDS = 120
CONTAINER_MEMORY = "384m"
DISK_RESERVE_BYTES = 2 * 1024 * 1024 * 1024
CONTAINER_ID = re.compile(r"[0-9a-f]{64}\Z")


class SnapshotScopeError(RuntimeError):
    """Safe, metadata-only diagnostic. Failure always blocks upload."""


def _run(args: list[str], *, timeout: float = 20, check: bool = True,
         env: dict[str, str] | None = None, pass_fds: tuple[int, ...] = ()) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                                check=False, env=env, pass_fds=pass_fds)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SnapshotScopeError("snapshot_scope_command_failed_or_timed_out") from exc
    if check and result.returncode:
        raise SnapshotScopeError("snapshot_scope_command_failed")
    return result


def _snapshot_hash(path: Path) -> str:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_SNAPSHOT_BYTES:
                raise SnapshotScopeError("snapshot_scope_invalid_snapshot_file")
            digest = hashlib.sha256()
            received = 0
            while chunk := source.read(1024 * 1024):
                received += len(chunk)
                if received > before.st_size:
                    raise SnapshotScopeError("snapshot_scope_snapshot_changed")
                digest.update(chunk)
            after = os.fstat(source.fileno())
            if received != before.st_size or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                raise SnapshotScopeError("snapshot_scope_snapshot_changed")
            return digest.hexdigest()
    except OSError as exc:
        raise SnapshotScopeError("snapshot_scope_snapshot_unreadable") from exc


def _inspect(docker: str, container: str) -> dict:
    try:
        rows = json.loads(_run([docker, "inspect", container]).stdout)
        if len(rows) != 1 or rows[0]["Id"] != container:
            raise ValueError
        return rows[0]
    except (ValueError, KeyError, TypeError) as exc:
        raise SnapshotScopeError("snapshot_scope_container_identity_unverified") from exc


def _remove_success_storage(work: Path, storage_stat: os.stat_result,
                            work_stat: os.stat_result) -> None:
    """Delete only our successful disposable copy using fd-relative operations."""
    if not shutil.rmtree.avoids_symlink_attacks:
        raise SnapshotScopeError("snapshot_scope_safe_cleanup_unavailable")
    descriptor = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        current_work = os.fstat(descriptor)
        current = os.stat("storage", dir_fd=descriptor, follow_symlinks=False)
        if ((current_work.st_dev, current_work.st_ino) != (work_stat.st_dev, work_stat.st_ino)
                or (current.st_dev, current.st_ino) != (storage_stat.st_dev, storage_stat.st_ino)
                or not stat.S_ISDIR(current.st_mode)):
            raise SnapshotScopeError("snapshot_scope_storage_identity_changed")
        shutil.rmtree("storage", dir_fd=descriptor)
    finally:
        os.close(descriptor)


def _pin_namespace(docker: str, container: str, snapshot: Path, storage: Path) -> int:
    info = _inspect(docker, container)
    config = info["HostConfig"]
    mounts = {(m["Source"], m["Destination"], m["RW"]) for m in info["Mounts"]}
    if (info.get("Image") != QDRANT_IMAGE or config.get("NetworkMode") != "none"
            or config.get("PortBindings") or config.get("Privileged")
            or config.get("Memory") != 384 * 1024 * 1024 or config.get("NanoCpus") != 1_000_000_000
            or mounts != {(str(snapshot), "/input/source.snapshot", False), (str(storage), "/qdrant/storage", True)}
            or not info["State"].get("Running")):
        raise SnapshotScopeError("snapshot_scope_container_isolation_unverified")
    pid = info["State"]["Pid"]
    if type(pid) is not int or pid <= 1:
        raise SnapshotScopeError("snapshot_scope_invalid_container_pid")
    fd = None
    try:
        # Pin the namespace object, not a reusable PID pathname. A process exit
        # after this point cannot redirect nsenter into a different namespace.
        fd = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY)
        if os.fstat(fd).st_ino == os.stat("/proc/self/ns/net").st_ino:
            raise SnapshotScopeError("snapshot_scope_host_namespace_forbidden")
        if container not in Path(f"/proc/{pid}/cgroup").read_text():
            raise SnapshotScopeError("snapshot_scope_process_owner_unverified")
        second = _inspect(docker, container)
        if not second["State"].get("Running") or second["State"].get("Pid") != pid:
            raise SnapshotScopeError("snapshot_scope_container_changed")
        return fd
    except Exception:
        if fd is not None:
            os.close(fd)
        raise


_CHECKER = r'''import hashlib,json,os,resource,socket,sys,time,urllib.request
from pathlib import Path
resource.setrlimit(resource.RLIMIT_AS,(128*1024*1024,128*1024*1024))
resource.setrlimit(resource.RLIMIT_CPU,(60,60))
try:
    if {name for _,name in socket.if_nameindex()} != {'lo'}:
        raise RuntimeError('non_loopback_interface')
    if any(len(x.split()) < 2 or x.split()[1] == '00000000' for x in Path('/proc/net/route').read_text().splitlines()[1:]):
        raise RuntimeError('outbound_route')
    sys.path.insert(0,sys.argv[1])
    from memorybridge.upload_scope import observe_scope
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline=time.monotonic()+float(sys.argv[5])
    while True:
        try:
            with opener.open('http://127.0.0.1:6333/healthz',timeout=2) as response:
                if response.status == 200:
                    break
        except Exception:
            if time.monotonic() >= deadline:
                raise RuntimeError('qdrant_startup_timeout') from None
            time.sleep(0.2)
    def qdrant_json(method,path,body=None):
        if method == 'POST' and path.endswith('/points/scroll'):
            body=dict(body)
            projection=dict(body.get('with_payload') or {})
            projection['include']=list(dict.fromkeys([*projection.get('include',[]),'content']))
            body['with_payload']=projection
        data=None if body is None else json.dumps(body).encode()
        request=urllib.request.Request('http://127.0.0.1:6333'+path,data=data,method=method,headers={'Content-Type':'application/json'})
        with opener.open(request,timeout=5) as response:
            raw=response.read(32*1024*1024+1)
        if len(raw)>32*1024*1024:
            raise RuntimeError('response_too_large')
        response=json.loads(raw)
        if method == 'POST' and path.endswith('/points/scroll'):
            for point in response['result']['points']:
                payload=point['payload']
                content=payload.pop('content',None)
                if not isinstance(content,str) or hashlib.sha256(content.encode('utf-8',errors='replace')).hexdigest() != payload.get('content_hash'):
                    raise RuntimeError('raw_content_hash_mismatch')
        return response
    result=observe_scope(qdrant_json,sys.argv[2],Path(sys.argv[3]),sys.argv[4])
    print(json.dumps(result,sort_keys=True))
except Exception:
    print(json.dumps({'check_passed':False,'reason':'snapshot_scope_isolated_observation_failed'}))
    sys.exit(1)
'''


def verify_snapshot_scope(snapshot_path: Path, collection: str, policy_path: Path,
                          pinned_policy_sha256: str, evidence_dir: Path) -> dict:
    """Fail closed before upload unless actual snapshot contents match local policy.

    The caller has already checked the downloaded Qdrant SHA/size. This verifier
    additionally pins its own SHA across the isolated inspection and returns it
    so the caller can bind the gate to that exact downloaded artifact.
    """
    if collection != "memorybridge_raw":
        raise SnapshotScopeError("snapshot_scope_collection_mismatch")
    snapshot_path, policy_path = Path(snapshot_path), Path(policy_path)
    if snapshot_path.is_symlink() or policy_path.is_symlink():
        raise SnapshotScopeError("snapshot_scope_symlinks_forbidden")
    snapshot, policy = snapshot_path.resolve(strict=True), policy_path.resolve(strict=True)
    if any(char in str(snapshot) for char in (",", "\n", "\r")):
        raise SnapshotScopeError("snapshot_scope_unsupported_mount_path")
    read_policy(policy, pinned_policy_sha256)
    initial_hash = _snapshot_hash(snapshot)
    docker, nsenter = shutil.which("docker"), shutil.which("nsenter")
    if not docker or not nsenter:
        raise SnapshotScopeError("snapshot_scope_existing_runtime_required")
    if _run([docker, "image", "inspect", QDRANT_IMAGE, "--format", "{{.Id}}" ]).stdout.strip() != QDRANT_IMAGE:
        raise SnapshotScopeError("snapshot_scope_pinned_image_missing")
    root = Path(evidence_dir)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Admission, not a filesystem quota: reserve ample restore/index expansion
    # plus free host headroom. This check never deletes old evidence to fit.
    required_free = DISK_RESERVE_BYTES + max(DISK_RESERVE_BYTES, snapshot.stat().st_size * 8)
    if shutil.disk_usage(root).free < required_free:
        raise SnapshotScopeError("snapshot_scope_insufficient_local_disk")
    work = root / ("snapshot-scope-" + uuid.uuid4().hex)
    work.mkdir(mode=0o700)
    work = work.resolve(strict=True)
    if any(char in str(work) for char in (",", "\n", "\r")):
        raise SnapshotScopeError("snapshot_scope_unsupported_evidence_path")
    storage = work / "storage"
    storage.mkdir(mode=0o700)
    storage_stat, work_stat = storage.stat(), work.stat()
    checker = work / "scope-check.py"
    checker.write_text(_CHECKER)
    checker.chmod(0o600)
    name = "mb-snapshot-scope-" + uuid.uuid4().hex
    container = None
    namespace_fd = None
    result = {"schema": 1, "ok": False, "snapshot_sha256": initial_hash,
              "policy_sha256": pinned_policy_sha256, "evidence_dir": str(work),
              "network": "none", "qdrant_image": QDRANT_IMAGE,
              "disk_admission_required_bytes": required_free}
    try:
        created = _run([docker, "create", "--pull=never", "--name", name,
                        "--label", "memorybridge.snapshot-scope=" + name, "--network", "none",
                        "--memory", CONTAINER_MEMORY, "--cpus", "1", "--pids-limit", "128",
                        "--mount", f"type=bind,src={storage},dst=/qdrant/storage",
                        "--mount", f"type=bind,src={snapshot},dst=/input/source.snapshot,readonly",
                        QDRANT_IMAGE, "./qdrant", "--disable-telemetry", "--snapshot",
                        "/input/source.snapshot:memorybridge_raw"])
        container = created.stdout.strip()
        if not CONTAINER_ID.fullmatch(container):
            container = None
            raise SnapshotScopeError("snapshot_scope_create_outcome_uncertain")
        _run([docker, "start", container])
        namespace_fd = _pin_namespace(docker, container, snapshot, storage)
        clean_env = {"PATH": "/usr/bin:/bin", "HOME": str(work), "PYTHONDONTWRITEBYTECODE": "1"}
        observed = _run([nsenter, f"--net=/proc/self/fd/{namespace_fd}", sys.executable, "-I", "-B", str(checker),
                         str(Path(__file__).resolve().parent.parent), collection, str(policy),
                         pinned_policy_sha256, str(STARTUP_SECONDS)], timeout=CHECK_SECONDS,
                        check=False, env=clean_env, pass_fds=(namespace_fd,))
        (work / "checker-exit.json").write_text(json.dumps({"returncode": observed.returncode}) + "\n")
        if observed.returncode:
            raise SnapshotScopeError("snapshot_scope_check_failed")
        try:
            observation = json.loads(observed.stdout)
        except (ValueError, TypeError) as exc:
            raise SnapshotScopeError("snapshot_scope_invalid_check_result") from exc
        result["observation"] = observation
        if observation.get("check_passed") is not True:
            raise SnapshotScopeError("snapshot_scope_not_authorized")
        read_policy(policy, pinned_policy_sha256)
        if _snapshot_hash(snapshot) != initial_hash:
            raise SnapshotScopeError("snapshot_scope_snapshot_changed")
        result["ok"] = True
    except Exception as exc:
        result["reason"] = str(exc) if isinstance(exc, SnapshotScopeError) else "snapshot_scope_verification_failed"
    finally:
        if namespace_fd is not None:
            os.close(namespace_fd)
        if container is None:
            try:
                probe = _run([docker, "inspect", name], check=False)
                if probe.returncode == 0:
                    rows = json.loads(probe.stdout)
                    candidate = rows[0]
                    if (len(rows) == 1 and CONTAINER_ID.fullmatch(candidate.get("Id", ""))
                            and candidate.get("Image") == QDRANT_IMAGE
                            and candidate.get("Config", {}).get("Labels", {}).get("memorybridge.snapshot-scope") == name):
                        container = candidate["Id"]
                    else:
                        result["reason"] = "snapshot_scope_create_outcome_uncertain"
            except Exception:
                result["reason"] = "snapshot_scope_create_outcome_uncertain"
        if container:
            try:
                _run([docker, "stop", "--timeout", "5", container], timeout=15, check=False)
                logs = _run([docker, "logs", "--tail", "200", container], check=False)
                (work / "qdrant.log").write_text((logs.stdout or "") + (logs.stderr or ""))
                _run([docker, "rm", container])
                result["temporary_container_removed"] = True
            except Exception:
                result["ok"] = False
                result["reason"] = "snapshot_scope_cleanup_failed"
                result["temporary_container_removed"] = False
        if result["ok"] is True and result.get("temporary_container_removed") is True:
            try:
                _remove_success_storage(work, storage_stat, work_stat)
                result["successful_disposable_storage_removed"] = True
            except Exception:
                result["ok"] = False
                result["reason"] = "snapshot_scope_storage_cleanup_failed"
        else:
            result["failed_storage_preserved"] = True
        receipt = work / "result.json"
        receipt.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
        receipt.chmod(0o600)
    if result["ok"] is not True:
        raise SnapshotScopeError(result.get("reason", "snapshot_scope_verification_failed"))
    return result
