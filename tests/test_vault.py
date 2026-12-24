from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path

import pytest

from memorybridge.config import Settings
from memorybridge.server import build_server
from memorybridge.vault import (
    SecretVault,
    VaultAuthorizationError,
    initialize_key,
    parse_acl,
    parse_connectors,
)


def _vault(tmp_path: Path, *, connector: Path | None = None) -> SecretVault:
    key = tmp_path / "vault" / "master.key"
    initialize_key(key)
    connectors = {"test": (str(connector),)} if connector else {}
    return SecretVault(
        db_path=tmp_path / "vault" / "vault.sqlite3",
        key_path=key,
        acl={"device-a": frozenset({"server-prod"})},
        connectors=connectors,
    )


def test_key_and_database_are_owner_only_and_payload_is_encrypted(tmp_path: Path):
    vault = _vault(tmp_path)
    try:
        result = vault.put(
            alias="server-prod",
            value="secret-value-never-in-qdrant",
            kind="ssh_private_key",
            username="root",
            connectors=(),
        )
        assert result["stored"] is True
        assert stat.S_IMODE((tmp_path / "vault" / "master.key").stat().st_mode) == 0o600
        assert stat.S_IMODE((tmp_path / "vault" / "vault.sqlite3").stat().st_mode) == 0o600
        assert "value" not in json.dumps(vault.list_metadata(("device-a",)))
        assert "secret-value-never-in-qdrant" not in (tmp_path / "vault" / "vault.sqlite3").read_bytes().decode(
            "utf-8", errors="ignore"
        )
        assert vault.local_read("server-prod")["value"] == "secret-value-never-in-qdrant"
    finally:
        vault.close()


def test_acl_denies_other_device(tmp_path: Path):
    vault = _vault(tmp_path)
    try:
        vault.put(alias="server-prod", value="secret", kind="generic", username=None, connectors=())
        with pytest.raises(VaultAuthorizationError):
            vault._authorize(("device-b",), "server-prod")
    finally:
        vault.close()


@pytest.mark.asyncio
async def test_connector_receives_secret_but_result_is_redacted(tmp_path: Path):
    connector = tmp_path / "connector.py"
    connector.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "payload = json.load(sys.stdin)\n"
        "print(json.dumps({'alias': payload['alias'], 'echo': payload['value'], 'user': payload['username']}))\n",
        encoding="utf-8",
    )
    connector.chmod(0o700)
    vault = _vault(tmp_path, connector=connector)
    try:
        vault.put(
            alias="server-prod",
            value="secret-value",
            kind="generic",
            username="root",
            connectors=("test",),
        )
        result = await vault.use(
            principals=("device-a",),
            alias="server-prod",
            connector="test",
            parameters={"command": "status"},
        )
        assert result["used"] is True
        assert "secret-value" not in result["result"]
        assert "root" not in result["result"]
        assert "[REDACTED]" in result["result"]
    finally:
        vault.close()


def test_acl_and_connector_parsers():
    assert parse_acl("device-a=server-prod,github;device-b=*") == {
        "device-a": frozenset({"server-prod", "github"}),
        "device-b": frozenset({"*"}),
    }
    command = parse_connectors("test=/usr/bin/env python3 /opt/connector.py --safe")
    assert command["test"] == ("/usr/bin/env", "python3", "/opt/connector.py", "--safe")


def test_vault_mcp_tools_are_opt_in(tmp_path: Path):
    key = tmp_path / "master.key"
    initialize_key(key)
    server = build_server(
        Settings(
            vault_enabled=True,
            vault_db_path=tmp_path / "vault.sqlite3",
            vault_key_file=key,
            vault_acl="memorybridge-device-1=*",
            vault_connectors="",
        )
    )
    try:
        names = {tool.name for tool in asyncio.run(server.list_tools())}
        assert {"credential_list", "credential_use"} <= names
    finally:
        server._memorybridge_vault.close()
        asyncio.run(server._memorybridge_service.close())
