import io
import os
import shlex
import shutil
import subprocess
import tarfile

import pytest

from memorybridge.vault import SecretVault, initialize_key
from scripts import memorybridge_service_backup as service
from scripts.memorybridge_service_backup import private_file, sqlite_snapshot, validate_vault, verify_archive


def test_cloud_readback_uses_private_mount_and_bounded_read(tmp_path, monkeypatch):
    calls = []
    payload = b"encrypted archive"
    monkeypatch.setattr(service, "run", lambda args, **kwargs: calls.append((args, kwargs)) or payload)
    target = tmp_path / "readback.age"
    service.cloud_readback(service.cloud.CLOUD_MOUNT + "/a 'quoted'.age", target, len(payload))
    assert target.read_bytes() == payload
    assert target.stat().st_mode & 0o777 == 0o600
    args, kwargs = calls[0]
    assert args[:3] == ["docker", "exec", service.cloud.CLOUD_CONTAINER]
    assert args[5] == service.cloud._WATCHDOG_SHELL
    *timeout, pinned = shlex.split(args[-1])
    assert timeout == ["timeout", "-k", "5", "300", "sh", "-c"]
    assert '65735546' in pinned
    assert shlex.split(pinned)[-4:] == ["head", "-c", str(len(payload) + 1), "./a 'quoted'.age"]
    assert kwargs["timeout"] == 310


@pytest.mark.parametrize("payload", [b"", b"short", b"too many bytes"])
def test_cloud_readback_rejects_incomplete_or_oversized_data(tmp_path, monkeypatch, payload):
    monkeypatch.setattr(service, "run", lambda *args, **kwargs: payload)
    target = tmp_path / "readback.age"
    with pytest.raises(RuntimeError, match="size differs"):
        service.cloud_readback(service.cloud.CLOUD_MOUNT + "/test.age", target, 10)
    assert not target.exists()


def test_cloud_readback_refuses_host_path(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "run", lambda *args, **kwargs: pytest.fail("must not start read"))
    with pytest.raises(service.cloud.BackupError):
        service.cloud_readback("/etc/passwd", tmp_path / "readback.age", 10)


def test_online_vault_copy_can_decrypt_without_original_database(tmp_path):
    key = tmp_path / "source" / "master.key"
    initialize_key(key)
    source = key.parent / "vault.sqlite3"
    vault = SecretVault(db_path=source, key_path=key, acl={}, connectors={})
    try:
        vault.put(alias="test", value="not-a-production-secret", kind="generic", username=None, connectors=())
        target = tmp_path / "copy.sqlite3"
        sqlite_snapshot(source, target)
        assert validate_vault(target, key) == 1
    finally:
        vault.close()


def test_recovery_identity_must_be_private_regular_file(tmp_path):
    key = tmp_path / "key"
    key.write_text("test")
    key.chmod(0o644)
    with pytest.raises(ValueError):
        private_file(key)
    key.chmod(0o600)
    private_file(key)
    link = tmp_path / "link"
    link.symlink_to(key)
    with pytest.raises(ValueError):
        private_file(link)


@pytest.mark.parametrize("name", ["../escape", "/etc/password"])
def test_recovery_refuses_unsafe_archive_paths(tmp_path, name):
    path = tmp_path / "bad.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        item = tarfile.TarInfo(name)
        item.size = 1
        archive.addfile(item, io.BytesIO(b"x"))
    with pytest.raises(ValueError, match="unsafe"):
        verify_archive(path, tmp_path)


@pytest.mark.skipif(shutil.which("age") is None, reason="age CLI not installed")
def test_age_round_trip_and_wrong_key_fail_closed(tmp_path):
    original = tmp_path / "data"
    original.write_bytes(os.urandom(4096))
    key, wrong = tmp_path / "key", tmp_path / "wrong"
    for path in (key, wrong):
        subprocess.run(["age-keygen", "-o", str(path)], check=True, capture_output=True)
    recipient = subprocess.check_output(["age-keygen", "-y", str(key)]).decode().strip()
    encrypted, restored = tmp_path / "data.age", tmp_path / "restored"
    subprocess.run(["age", "-r", recipient, "-o", str(encrypted), str(original)], check=True)
    subprocess.run(["age", "-d", "-i", str(key), "-o", str(restored), str(encrypted)], check=True)
    assert restored.read_bytes() == original.read_bytes()
    result = subprocess.run(["age", "-d", "-i", str(wrong), str(encrypted)], capture_output=True)
    assert result.returncode != 0
