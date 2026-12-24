import json
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import build_worker_image as builder
from scripts import redeploy_preserving_config as rollout

PIN = "sha256:" + "1" * 64
OTHER = "sha256:" + "2" * 64


def safe_permissions():
    return {
        "service_uid": 10001,
        "installed_permissions": {
            ".": {"uid": 0, "gid": 0, "mode": 0o755, "directory": True,
                  "symlink": False, "writable_by_service": False},
            "worker.py": {"uid": 0, "gid": 0, "mode": 0o644, "directory": False,
                          "symlink": False, "writable_by_service": False},
        },
        "app_root_permissions": {"uid": 10001, "gid": 10001, "mode": 0o755, "directory": True,
                                 "symlink": False, "writable_by_service": True},
    }


@pytest.fixture
def image_pin(tmp_path, monkeypatch):
    path = tmp_path / "worker-image.json"
    path.write_text(json.dumps({"schema": 1, "container": "memorybridge-worker", "image_id": PIN}))
    monkeypatch.setattr(rollout, "WORKER_IMAGE_MANIFEST", path)
    return path


def test_worker_wrong_image_rejected_before_container_reads_or_mutation(image_pin, monkeypatch):
    calls = []

    def api(method, path, *args, **kwargs):
        calls.append((method, path))
        return {"Id": OTHER}

    monkeypatch.setattr(rollout, "api", api)
    with pytest.raises(RuntimeError, match="worker image does not match"):
        rollout.redeploy("old-tag", "candidate", containers=("memorybridge-worker",))
    assert calls == [("GET", "/images/old-tag/json")]


@pytest.mark.parametrize("content", ["{", "null", "[]", "{}", '{"schema":2}',
                                    json.dumps({"schema": True, "container": "memorybridge-worker",
                                                "image_id": PIN}),
                                    json.dumps({"schema": 1, "container": "memorybridge-worker",
                                                "image_id": "mutable-tag"})])
def test_malformed_worker_policy_fails_closed(image_pin, content):
    image_pin.write_text(content)
    with pytest.raises((ValueError, TypeError)):
        rollout.verify_worker_image_pin({"Id": PIN}, ("memorybridge-worker",))


def test_missing_worker_policy_fails_closed_but_api_only_does_not_need_it(image_pin):
    image_pin.unlink()
    with pytest.raises(FileNotFoundError):
        rollout.verify_worker_image_pin({"Id": PIN}, ("memorybridge-worker",))
    rollout.verify_worker_image_pin({"Id": OTHER}, ("memorybridge-chatgpt",))


def test_alias_resolves_to_pinned_id_and_only_selected_worker_is_replaced(image_pin, monkeypatch):
    calls = []
    profile = {"Id": "old-container", "Config": {"Env": ["TOKEN=private"], "Cmd": ["memorybridge-worker"]},
               "HostConfig": {"NetworkMode": "host"}}

    def api(method, path, data=None, **kwargs):
        calls.append((method, path, data))
        if path.startswith("/images/"):
            return {"Id": PIN}
        if kwargs.get("missing_ok"):
            return None
        if path == "/containers/memorybridge-worker/json":
            return profile
        if path == "/containers/create?name=memorybridge-worker":
            return {"Id": "new-container"}
        if path == "/containers/new-container/json":
            return {"State": {"Running": True}}
        return None

    monkeypatch.setattr(rollout, "api", api)
    monkeypatch.setattr(rollout.time, "sleep", lambda _: None)
    result = rollout.redeploy("same-image-alias", "candidate", containers=("memorybridge-worker",))
    created = next(data for method, path, data in calls if path.startswith("/containers/create?"))
    assert created["Image"] == PIN
    assert created["Cmd"] == ["memorybridge-worker"]
    assert "TOKEN=private" in created["Env"]
    assert len(result) == 1
    assert all("memorybridge-chatgpt" not in path for _, path, _ in calls)


@pytest.mark.parametrize("names", [(), ("unrelated",), ("memorybridge-worker", "memorybridge-worker")])
def test_invalid_or_duplicate_selection_is_rejected_without_docker_access(monkeypatch, names):
    monkeypatch.setattr(rollout, "api", lambda *a, **k: pytest.fail("must reject before Docker access"))
    with pytest.raises(ValueError):
        rollout.redeploy("candidate", "suffix", containers=names)


@pytest.fixture
def build_root(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "deploy").mkdir(parents=True)
    (root / "memorybridge").mkdir()
    (root / "memorybridge" / "__init__.py").write_text("")
    (root / "memorybridge" / "worker.py").write_text("print('synthetic')\n")
    (root / "deploy" / "worker-image.json").write_text(json.dumps({
        "base_image": "memorybridge:base", "base_image_id": PIN,
    }))
    recipe = Path(builder.__file__).resolve().parents[1] / "deploy" / "Dockerfile.worker"
    (root / "deploy" / "Dockerfile.worker").write_text(recipe.read_text())
    monkeypatch.setattr(builder, "ROOT", root)
    monkeypatch.setattr(builder, "probe_package", lambda _: {
        **safe_permissions(), "package_dir": "/usr/local/lib/python3.12/site-packages/memorybridge",
        "files": builder.source_inventory(root / "memorybridge"),
        "app_files": builder.source_inventory(root / "memorybridge"),
    })
    return root


def test_source_context_excludes_bytecode_and_non_python_data(build_root):
    source = build_root / "memorybridge"
    (source / "__pycache__").mkdir()
    (source / "__pycache__" / "unwanted.py").write_text("ignored")
    (source / ".env").write_text("SECRET=not-copied")
    (source / "worker.pyc").write_bytes(b"ignored")
    assert set(builder.source_inventory(source)) == {"__init__.py", "worker.py"}


def test_source_symlink_is_rejected(build_root):
    source = build_root / "memorybridge"
    (source / "alias.py").symlink_to(source / "worker.py")
    with pytest.raises(ValueError, match="symlinks"):
        builder.source_inventory(source)


def test_wrong_base_rejects_before_build_or_context_creation(build_root, tmp_path, monkeypatch):
    monkeypatch.setattr(builder, "inspect_image", lambda _: {"Id": OTHER})
    context = tmp_path / "context"
    with pytest.raises(ValueError, match="base image"):
        builder.build_worker_image("memorybridge:new", context)
    assert not context.exists()


def test_existing_tag_is_never_overwritten(build_root, tmp_path, monkeypatch):
    monkeypatch.setattr(builder, "inspect_image", lambda _: {"Id": PIN})
    monkeypatch.setattr(builder.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=OTHER))
    with pytest.raises(ValueError, match="already exists"):
        builder.build_worker_image("memorybridge:new", tmp_path / "context")


def test_copy_only_build_does_not_activate_or_update_pin(build_root, tmp_path, monkeypatch):
    calls = []
    context = tmp_path / "context"
    original_pin = (build_root / "deploy" / "worker-image.json").read_bytes()
    (build_root / "memorybridge" / "worker.py").chmod(0o600)
    (build_root / "memorybridge").chmod(0o700)
    base = {"Id": PIN, "RootFS": {"Layers": ["base-layer"]}}

    def inspect(name):
        if name == "memorybridge:base":
            return base
        command = next(cmd for cmd in calls if cmd[:2] == ["docker", "build"])
        tree = next(value.split("=", 1)[1] for value in command
                    if value.startswith("MEMORYBRIDGE_SOURCE_TREE_SHA256="))
        return {"Id": OTHER, "RootFS": {"Layers": ["base-layer", "copy-layer"]},
                "Config": {"Labels": {"memorybridge.repair.source-sha256": tree}}}

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(builder, "inspect_image", inspect)
    monkeypatch.setattr(builder.subprocess, "run", run)
    report = builder.build_worker_image("memorybridge:new", context)
    assert report["activated"] is False and report["policy_updated"] is False
    assert (build_root / "deploy" / "worker-image.json").read_bytes() == original_pin
    assert len(calls) == 2
    assert "--pull=false" in calls[1] and "--network=none" in calls[1]
    assert (context / "build-result.json").is_file()
    directives = {line.split()[0] for line in (context / "Dockerfile").read_text().splitlines()
                  if line.strip() and not line.startswith("#")}
    assert directives <= {"ARG", "FROM", "COPY", "LABEL"}
    recipe = (context / "Dockerfile").read_text()
    assert recipe.count("COPY --chown=10001:10001 memorybridge/") == 1
    assert "COPY --chown=0:0 memorybridge/ ${MEMORYBRIDGE_INSTALLED_PACKAGE_DIR}/" in recipe
    assert (context / "memorybridge" / "worker.py").stat().st_mode & 0o777 == 0o644
    assert (context / "memorybridge").stat().st_mode & 0o777 == 0o755
    assert report["installed_permissions_verified"] is True
    assert "${MEMORYBRIDGE_INSTALLED_PACKAGE_DIR}/" in recipe
    assert report["isolated_import_verified"] is True


def test_existing_context_is_preserved(build_root, tmp_path):
    context = tmp_path / "context"
    context.mkdir()
    evidence = context / "keep.txt"
    evidence.write_text("keep")
    with pytest.raises(ValueError, match="already exist"):
        builder.build_worker_image("memorybridge:new", context)
    assert evidence.read_text() == "keep"


def test_api_only_rollout_preserves_worker_independence(image_pin, monkeypatch):
    image_pin.unlink()
    calls = []
    profile = {"Id": "old-api", "Config": {"Env": ["TOKEN=private"], "Cmd": ["memorybridge-server"]},
               "HostConfig": {"NetworkMode": "host"}}

    def api(method, path, data=None, **kwargs):
        calls.append((method, path, data))
        if path.startswith("/images/"):
            return {"Id": OTHER}
        if kwargs.get("missing_ok"):
            return None
        if path == "/containers/memorybridge-chatgpt/json":
            return profile
        if path == "/containers/create?name=memorybridge-chatgpt":
            return {"Id": "new-api"}
        if path == "/containers/new-api/json":
            return {"State": {"Running": True}}
        return None

    monkeypatch.setattr(rollout, "api", api)
    monkeypatch.setattr(rollout.socket, "create_connection", lambda *a, **k: nullcontext())
    result = rollout.redeploy("api-only", "candidate", containers=("memorybridge-chatgpt",))
    created = next(data for _, path, data in calls if path.startswith("/containers/create?"))
    assert created["Image"] == OTHER
    assert len(result) == 1
    assert all("memorybridge-worker" not in path for _, path, _ in calls)


@pytest.mark.parametrize("base_changed", [False, True])
def test_wrong_build_ancestry_or_changed_base_rejected(build_root, tmp_path, monkeypatch, base_changed):
    base_reads = 0

    def inspect(name):
        nonlocal base_reads
        if name == "memorybridge:base":
            base_reads += 1
            image_id = OTHER if base_changed and base_reads > 1 else PIN
            return {"Id": image_id, "RootFS": {"Layers": ["base-layer"]}}
        return {"Id": OTHER, "RootFS": {"Layers": ["wrong-base", "copy-layer"]}}

    monkeypatch.setattr(builder, "inspect_image", inspect)
    monkeypatch.setattr(builder.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=""))
    context = tmp_path / "context"
    with pytest.raises(RuntimeError, match="base changed"):
        builder.build_worker_image("memorybridge:new", context)
    assert context.is_dir()
    assert not (context / "build-result.json").exists()


@pytest.mark.parametrize("bad_path,bad_entry", [(False, False), (True, False), (False, True)])
def test_isolated_probe_checks_real_console_path_and_cleans_owned_container(monkeypatch, bad_path, bad_entry):
    container = "a" * 64
    directory = "/app/memorybridge" if bad_path else "/usr/local/lib/python3.12/site-packages/memorybridge"
    report = {**safe_permissions(), "package_dir": directory, "entry_point": "memorybridge.worker:main",
              "entry_file": "/app/memorybridge/worker.py" if bad_entry else directory + "/worker.py",
              "files": {}, "app_files": {}, "console_launcher_verified": True}
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[1] == "create":
            return SimpleNamespace(stdout=container + "\n")
        if command[1] == "start":
            return SimpleNamespace(stdout=json.dumps(report))
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(builder.subprocess, "run", run)
    if bad_path or bad_entry:
        with pytest.raises(RuntimeError):
            builder.probe_package(PIN)
    else:
        assert builder.probe_package(PIN) == report
    assert calls[-1] == ["docker", "rm", "--force", container]
    create = calls[0]
    assert "-I" in create and "-B" in create
    assert "--network=none" in create and "--read-only" in create and "--cap-drop=ALL" in create
    assert "--entrypoint=python" in create
    assert "runpy.run_path" in create[-1] and "asyncio.run = intercept" in create[-1]
    assert "sys.path.insert(0, str(launcher.parent))" in create[-1]
    assert "--volume" not in create and "--publish" not in create


def test_probe_timeout_still_cleans_owned_container(monkeypatch):
    container = "b" * 64
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[1] == "create":
            return SimpleNamespace(stdout=container)
        if command[1] == "start":
            raise subprocess.TimeoutExpired(command, 45)
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(builder.subprocess, "run", run)
    with pytest.raises(subprocess.TimeoutExpired):
        builder.probe_package(PIN)
    assert calls[-1] == ["docker", "rm", "--force", container]


def test_app_only_update_is_rejected_even_when_label_matches(build_root, tmp_path, monkeypatch):
    calls = []
    base = {"Id": PIN, "RootFS": {"Layers": ["base-layer"]}}
    hashes = builder.source_inventory(build_root / "memorybridge")

    def inspect(name):
        if name == "memorybridge:base":
            return base
        command = next(cmd for cmd in calls if cmd[:2] == ["docker", "build"])
        tree = next(value.split("=", 1)[1] for value in command
                    if value.startswith("MEMORYBRIDGE_SOURCE_TREE_SHA256="))
        return {"Id": OTHER, "RootFS": {"Layers": ["base-layer", "copy-layer"]},
                "Config": {"Labels": {"memorybridge.repair.source-sha256": tree}}}

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdout="")

    def probe(image):
        return {**safe_permissions(), "package_dir": "/usr/local/lib/python3.12/site-packages/memorybridge",
                "files": {"worker.py": "old-installed-code"} if image == OTHER else hashes,
                "app_files": hashes}

    monkeypatch.setattr(builder, "inspect_image", inspect)
    monkeypatch.setattr(builder, "probe_package", probe)
    monkeypatch.setattr(builder.subprocess, "run", run)
    context = tmp_path / "context"
    with pytest.raises(RuntimeError, match="isolated imports"):
        builder.build_worker_image("memorybridge:new", context)
    assert not (context / "build-result.json").exists()


@pytest.mark.parametrize("field,value", [("uid", 10001), ("gid", 10001), ("mode", 0o666),
                                         ("symlink", True), ("writable_by_service", True)])
def test_service_writable_or_changed_installed_permissions_fail_closed(field, value):
    report = safe_permissions()
    report["installed_permissions"]["worker.py"][field] = value
    with pytest.raises(RuntimeError, match="root ownership"):
        builder.validate_installed_permissions(report)


def test_unsafe_base_fails_before_build(build_root, tmp_path, monkeypatch):
    monkeypatch.setattr(builder, "inspect_image", lambda _: {"Id": PIN})
    monkeypatch.setattr(builder.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=""))
    report = safe_permissions()
    report["installed_permissions"]["."]["uid"] = 10001
    monkeypatch.setattr(builder, "probe_package", lambda _: report)
    context = tmp_path / "context"
    with pytest.raises(RuntimeError, match="root ownership"):
        builder.build_worker_image("memorybridge:new", context)
    assert not context.exists()


def test_source_tree_hash_uses_compact_canonical_json(build_root):
    import hashlib

    hashes = builder.source_inventory(build_root / "memorybridge")
    expected = hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    spaced = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    assert expected != spaced
    source = Path(builder.__file__).read_text()
    assert 'json.dumps(hashes, sort_keys=True, separators=(",", ":"))' in source
