from __future__ import annotations

import json
from pathlib import Path

import asyncssh
import pytest

from memorybridge.vault import SecretVault, VaultError, initialize_key


def open_vault(tmp_path: Path, **kwargs):
    key = tmp_path / "master.key"
    initialize_key(key)
    return SecretVault(db_path=tmp_path / "vault.sqlite3", key_path=key,
                       acl={"owner": frozenset({"*"})}, connectors={}, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_pin", [True, False])
async def test_real_ssh_connector_requires_pin_and_redacts_password(tmp_path, valid_pin):
    password = 'example-"secret"-value'
    host_key = asyncssh.generate_private_key("ssh-ed25519")

    class SSHServer(asyncssh.SSHServer):
        def password_auth_supported(self):
            return True

        def validate_password(self, username, supplied):
            return username == "operator" and supplied == password

    def run(process):
        process.stdout.write(password.encode())
        process.exit(0)

    listener = await asyncssh.create_server(SSHServer, "127.0.0.1", 0, server_host_keys=[host_key],
                                           process_factory=run, encoding=None)
    pin = host_key if valid_pin else asyncssh.generate_private_key("ssh-ed25519")
    record = {"host": "127.0.0.1", "port": listener.get_port(), "username": "operator", "password": password,
              "known_hosts": f"[127.0.0.1]:{listener.get_port()} " + pin.export_public_key().decode()}
    vault = open_vault(tmp_path)
    try:
        vault.put(alias="server", value=json.dumps(record), kind="ssh", username=None, connectors=("ssh_exec",))
        metadata = vault.list_metadata(("owner",))[0]
        assert metadata["usable"] is True
        assert "command" in metadata["operations"]["ssh_exec"]["parameters"]
        if valid_pin:
            result = await vault.use(principals=("owner",), alias="server", parameters={"command": "status"})
            assert json.loads(result["result"])["stdout"] == "[REDACTED]"
            assert result["connector"] == "ssh_exec"
        else:
            with pytest.raises(VaultError, match="connector failed"):
                await vault.use(principals=("owner",), alias="server", parameters={"command": "status"})
    finally:
        vault.close()
        listener.close()
        await listener.wait_closed()


@pytest.mark.asyncio
async def test_connector_stops_unbounded_output_and_times_out(tmp_path):
    import sys

    vault = open_vault(tmp_path, connector_timeout=1)
    vault.connectors["flood"] = (sys.executable, "-c", "import sys; sys.stdout.write('x'*1000000)")
    vault.connectors["wait"] = (sys.executable, "-c", "import time; time.sleep(30)")
    try:
        vault.put(alias="test", value="test-secret", kind="generic", username=None, connectors=("flood", "wait"))
        for connector, message in [("flood", "too large"), ("wait", "timed out")]:
            with pytest.raises(VaultError, match=message):
                await vault.use(principals=("owner",), alias="test", connector=connector)
        outcomes = [row[0] for row in vault._connection.execute("SELECT outcome FROM audit")]
        assert outcomes == ["output_too_large", "timeout"]
    finally:
        vault.close()
