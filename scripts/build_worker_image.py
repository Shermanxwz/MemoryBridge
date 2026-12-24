#!/usr/bin/env python3
"""Build a local COPY-only worker candidate. Never activate it or alter its image pin."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def inspect_image(name: str) -> dict:
    result = subprocess.run(["docker", "image", "inspect", name], check=True, capture_output=True, text=True)
    return json.loads(result.stdout)[0]


def probe_package(image_id: str) -> dict:
    """Inspect import/console paths in an owned container; never execute the worker coroutine."""
    code = """import asyncio, hashlib, importlib.metadata, inspect, json, os, pathlib, runpy, stat, sys
launcher = pathlib.Path(sys.executable).parent / 'memorybridge-worker'
sys.path.insert(0, str(launcher.parent))
import memorybridge
root = pathlib.Path(memorybridge.__file__).resolve().parent
entries = list(importlib.metadata.entry_points(group='console_scripts', name='memorybridge-worker'))
if len(entries) != 1:
    raise RuntimeError('expected one worker console entry point')
entry = entries[0]
loaded = entry.load()
console_runs = []
def intercept(coro, *args, **kwargs):
    console_runs.append(str(pathlib.Path(coro.cr_code.co_filename).resolve()))
    coro.close()
asyncio.run = intercept
try:
    runpy.run_path(str(launcher), run_name='__main__')
except SystemExit as exc:
    if exc.code not in (None, 0):
        raise
if console_runs != [str(root / 'worker.py')]:
    raise RuntimeError('actual console launcher did not enter the installed worker coroutine')
hashes = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
          for p in sorted(root.rglob('*.py')) if '__pycache__' not in p.parts}
app = pathlib.Path('/app/memorybridge')
app_hashes = {str(p.relative_to(app)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in sorted(app.rglob('*.py')) if '__pycache__' not in p.parts}
uid, groups = os.geteuid(), set(os.getgroups()) | {os.getegid()}
def permissions(path):
    meta = path.lstat()
    mode = stat.S_IMODE(meta.st_mode)
    writable = (uid == 0 or bool(mode & 0o002) or
                (meta.st_uid == uid and bool(mode & 0o200)) or
                (meta.st_gid in groups and bool(mode & 0o020)))
    return {'uid': meta.st_uid, 'gid': meta.st_gid, 'mode': mode,
            'directory': stat.S_ISDIR(meta.st_mode), 'symlink': stat.S_ISLNK(meta.st_mode),
            'writable_by_service': writable}
installed_permissions = {'.': permissions(root)}
installed_permissions.update({str(p.relative_to(root)): permissions(p) for p in sorted(root.rglob('*'))})
print(json.dumps({'package_dir': str(root), 'entry_point': entry.value,
                  'entry_file': str(pathlib.Path(inspect.getfile(loaded)).resolve()),
                  'console_launcher_verified': True, 'service_uid': uid,
                  'installed_permissions': installed_permissions, 'app_root_permissions': permissions(app),
                  'files': hashes, 'app_files': app_hashes}))
"""
    created = subprocess.run([
        "docker", "create", "--name", "memorybridge-build-probe-" + uuid.uuid4().hex,
        "--network=none", "--read-only", "--memory=128m", "--cpus=0.5", "--pids-limit=64",
        "--cap-drop=ALL", "--entrypoint=python", image_id, "-I", "-B", "-c", code,
    ], check=True, capture_output=True, text=True, timeout=30)
    container_id = created.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise RuntimeError("Docker did not return an owned probe container ID")
    try:
        result = subprocess.run(["docker", "start", "--attach", container_id],
                                check=True, capture_output=True, text=True, timeout=45)
        report = json.loads(result.stdout)
    finally:
        subprocess.run(["docker", "rm", "--force", container_id],
                       check=True, capture_output=True, text=True, timeout=30)
    directory = report.get("package_dir", "")
    if not re.fullmatch(r"/usr/local/lib/python3\.[0-9]+/site-packages/memorybridge", directory):
        raise RuntimeError("isolated import did not resolve a supported installed package path")
    if report.get("entry_point") != "memorybridge.worker:main" or report.get("entry_file") != directory + "/worker.py":
        raise RuntimeError("console entry point does not resolve to the installed worker module")
    if report.get("console_launcher_verified") is not True:
        raise RuntimeError("actual console launcher was not verified")
    validate_installed_permissions(report)
    return report


def validate_installed_permissions(report: dict) -> None:
    """Preserve the supported pinned base's root-owned, service-read-only package."""
    permissions = report.get("installed_permissions")
    uid = report.get("service_uid")
    if type(uid) is not int or uid <= 0 or not isinstance(permissions, dict) or "." not in permissions:
        raise RuntimeError("installed package ownership evidence is missing or unsafe")
    for entry in permissions.values():
        expected_mode = 0o755 if entry.get("directory") else 0o644
        if (entry.get("uid") != 0 or entry.get("gid") != 0 or entry.get("mode") != expected_mode
                or entry.get("symlink") is not False or entry.get("writable_by_service") is not False):
            raise RuntimeError("installed package must retain root ownership and service-read-only modes")


def source_inventory(source: Path) -> dict[str, str]:
    if source.is_symlink() or not source.is_dir():
        raise ValueError("source package must be a real directory")
    hashes = {}
    for path in sorted(source.rglob("*.py")):
        relative = path.relative_to(source)
        if "__pycache__" in relative.parts:
            continue
        if not path.is_file() or path.is_symlink() or any(p.is_symlink() for p in path.parents if p != source):
            raise ValueError("source package must not contain symlinks or non-regular Python files")
        hashes[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    if "worker.py" not in hashes or "__init__.py" not in hashes:
        raise ValueError("source package is incomplete")
    return hashes


def build_worker_image(tag: str, context: Path) -> dict:
    if not re.fullmatch(r"memorybridge:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
        raise ValueError("use a new local memorybridge image tag")
    if context.exists() or context.is_symlink():
        raise ValueError("build context must not already exist; failed evidence is retained")
    manifest = json.loads((ROOT / "deploy" / "worker-image.json").read_text())
    base_name, expected_base = manifest["base_image"], manifest["base_image_id"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", expected_base):
        raise ValueError("invalid base image ID")
    base = inspect_image(base_name)
    if base["Id"] != expected_base:
        raise ValueError("local base image does not match its immutable pin")
    existing = subprocess.run(["docker", "image", "ls", "--no-trunc", "--quiet", tag],
                              check=True, capture_output=True, text=True)
    if existing.stdout.strip():
        raise ValueError("output image tag already exists; refusing to replace it")
    base_probe = probe_package(expected_base)
    validate_installed_permissions(base_probe)
    installed_path = base_probe["package_dir"]
    source = ROOT / "memorybridge"
    hashes = source_inventory(source)
    tree = hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    context.mkdir(parents=True, exist_ok=False)
    for relative in hashes:
        target = context / "memorybridge" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, target)
        target.chmod(0o644)
    package_context = context / "memorybridge"
    for directory in [package_context, *[p for p in package_context.rglob("*") if p.is_dir()]]:
        directory.chmod(0o755)
    if source_inventory(package_context) != hashes:
        raise RuntimeError("source changed while copying; no image built")
    shutil.copyfile(ROOT / "deploy" / "Dockerfile.worker", context / "Dockerfile")
    subprocess.run([
        "docker", "build", "--pull=false", "--network=none",
        "--build-arg", "MEMORYBRIDGE_BASE_IMAGE=" + base_name,
        "--build-arg", "MEMORYBRIDGE_SOURCE_TREE_SHA256=" + tree,
        "--build-arg", "MEMORYBRIDGE_INSTALLED_PACKAGE_DIR=" + installed_path,
        "--tag", tag, str(context),
    ], check=True, timeout=120)
    image = inspect_image(tag)
    base_after = inspect_image(base_name)
    layers = base["RootFS"]["Layers"]
    if base_after["Id"] != expected_base or image["RootFS"]["Layers"][:len(layers)] != layers:
        raise RuntimeError("base changed or built image ancestry differs; do not activate the candidate")
    if image["Config"]["Labels"].get("memorybridge.repair.source-sha256") != tree:
        raise RuntimeError("built source label does not match; do not activate the candidate")
    isolated_probe = probe_package(image["Id"])
    validate_installed_permissions(base_probe)
    validate_installed_permissions(isolated_probe)
    if isolated_probe["app_root_permissions"] != base_probe["app_root_permissions"]:
        raise RuntimeError("app package directory ownership changed; do not activate the candidate")
    if (isolated_probe["package_dir"] != installed_path or isolated_probe["files"] != hashes
            or isolated_probe["app_files"] != hashes):
        raise RuntimeError("isolated imports or /app differ from current source; do not activate the candidate")
    report = {
        "built_at": datetime.now(UTC).isoformat(), "image": tag, "image_id": image["Id"],
        "base_image_id": expected_base, "source_tree_sha256": tree, "files": hashes,
        "installed_package_dir": installed_path, "isolated_import_verified": True,
        "console_entry_point_verified": True, "console_launcher_verified": True,
        "installed_permissions_verified": True,
        "installed_ownership": {"uid": 0, "gid": 0, "file_mode": "0644", "directory_mode": "0755"},
        "package_installs": 0, "network": "none",
        "activated": False, "policy_updated": False,
    }
    (context / "build-result.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--context", type=Path, required=True)
    args = parser.parse_args()
    result = build_worker_image(args.tag, args.context)
    print(json.dumps({k: v for k, v in result.items() if k != "files"}))
