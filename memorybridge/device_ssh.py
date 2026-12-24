"""Device-Bridge adapter for an operator-approved Vault alias with a pinned SSH host."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

MAX_OUTPUT = 48 * 1024
CONNECTOR_HELP = {"ssh_exec": {"parameters": {"command": "Shell command on the saved SSH target"}}}


def builtin_connectors() -> dict[str, tuple[str, ...]]:
    return {"ssh_exec": (sys.executable, "-m", "memorybridge.device_ssh")}


async def ssh_exec(value: str, parameters: dict[str, Any]) -> dict:
    import asyncssh

    if set(parameters) != {"command"} or not isinstance(parameters["command"], str):
        raise ValueError("provide only command; the target is saved in the vault")
    command = parameters["command"]
    if not command.strip() or len(command) > 16384:
        raise ValueError("invalid command")
    record = json.loads(value)
    if not all(isinstance(record.get(key), str) and record[key] for key in ("host", "username", "known_hosts")):
        raise ValueError("SSH record requires host, username and pinned known_hosts")
    keys = []
    if record.get("private_key"):
        keys = [asyncssh.import_private_key(record["private_key"], record.get("passphrase"))]
    if not keys and not record.get("password"):
        raise ValueError("SSH authentication missing")
    async with asyncssh.connect(
        record["host"], port=int(record.get("port", 22)), username=record["username"],
        password=record.get("password"), client_keys=keys,
        known_hosts=record["known_hosts"].encode(), config=None, agent_path=None,
        connect_timeout=10, login_timeout=10, encoding=None,
    ) as connection:
        async with connection.create_process(command, encoding=None) as process:
            process.stdin.write_eof()
            size = 0

            async def read(stream) -> str:
                nonlocal size
                chunks = []
                while chunk := await stream.read(4096):
                    size += len(chunk)
                    if size > MAX_OUTPUT:
                        raise ValueError("SSH output too large; limit command output")
                    chunks.append(chunk)
                return b"".join(chunks).decode("utf-8", errors="replace")

            stdout, stderr = await asyncio.gather(read(process.stdout), read(process.stderr))
            await process.wait_closed()
            return {"exit_status": process.exit_status, "stdout": stdout, "stderr": stderr}


def main() -> None:
    try:
        raw = sys.stdin.buffer.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise ValueError("input too large")
        request = json.loads(raw)
        result = asyncio.run(ssh_exec(request["value"], request.get("parameters") or {}))
        print(json.dumps(result, ensure_ascii=False))
    except Exception:
        # Keep connection errors and credential fields out of the caller's output.
        sys.exit(1)


if __name__ == "__main__":
    main()
