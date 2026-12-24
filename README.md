# MemoryBridge

**Durable AI memory and live control of your Windows and Linux devices, through one MCP server.**

[简体中文](README.zh-CN.md) · [Device-Bridge](packages/device-bridge/README.md) · [Architecture](ARCHITECTURE.md) · [Security](SECURITY.md) · [MIT](LICENSE)

An incident starts on a laptop, continues in a browser, and ends on a workstation. Your assistant can retrieve the last deployment decision, identify the right machine, inspect its screen, and run a check using a Vault alias. You decide which capabilities each deployment offers.

| Local-first memory & Living Truth | Device-Bridge & multimodal control |
| --- | --- |
| Capture client sessions to a durable spool. Reconcile into Qdrant, combine vector and lexical results, and keep source records available during embedding outages. | Enroll Windows and Linux machines through an outbound SSH tunnel. Device listeners stay on loopback. The controller holds the access keys. |
| Summarize daily activity, consolidate durable facts from quoted evidence, and refresh a compact brief as facts change. | Use an encrypted Credential Vault for shell access and a pinned **cua-driver** for native screenshots, accessibility trees and permitted desktop actions. |
| Keep local snapshots, optionally encrypt archives with age, and verify recovery from a separate Qdrant instance. | Enable GUI access per device. A key-free discovery catalog and a separate protected GUI registry feed the same MCP endpoint. |

```mermaid
flowchart LR
  Clients["Codex · Claude Code · Antigravity · DSH · OpenClaw · Hermes · ChatGPT"] --> MCP["MemoryBridge MCP"]
  Clients --> Spool["Local spool"]
  Spool --> MCP
  MCP --> Q["Qdrant · source + index"]
  Q --> Facts["Daily summaries · Living Truth"]
  Q --> Backup["Local snapshots · optional encrypted CloudDrive"]
  MCP --> Catalog["Device catalog"]
  MCP --> Vault["Vault + SSH adapter"]
  MCP --> GUI["GUI registry"]
  GUI --> Relay["Loopback relay"]
  Vault --> Relay
  Win["Windows · OpenSSH + cua-driver"] -->|outbound| Relay
  Lin["Linux · OpenSSH + cua-driver"] -->|outbound| Relay
```

## Explore an enrolled desktop

The controller is included under [packages/device-bridge](packages/device-bridge/). Connect the MCP client once and select an exact `device_name`. No password, private key or GUI token goes into the prompt.

| Step | Tool | Result |
| --- | --- | --- |
| Find the machine | `device_bridge_list`, `device_bridge_usage` | Platform, exact device name, authorized alias, shell syntax and GUI availability. A catalog entry alone does not prove connectivity. |
| Inspect a desktop | `device_gui_list`, `device_gui_state` | Optional live probe, window IDs, processes and UI elements. |
| See what the user sees | `device_gui_screenshot` | A native MCP image. Limit the capture to one window or request an accessibility tree alongside it. |
| Take one action | `device_gui_tools`, `device_gui_call` | Discover allowed actions at runtime, call one by name with its documented arguments, then inspect the resulting state. |
| Check the channel | `device_gui_session` | Review or reset the selected GUI session. |
| Run a command | `credential_use` | The Vault enforces subject and alias access. The SSH adapter checks the stored host key, sets timeouts and bounds output. Raw credentials stay with the connector. |

For a Linux machine enrolled as `lab-1`, call `device_gui_state` with `{"device_name":"lab-1"}`, choose a window, then pass its ID to `device_gui_screenshot`. To ask for the machine name, use the alias returned by `device_bridge_usage` with `credential_use`.

```json
{
  "alias": "device-lab-1-linux",
  "connector": "ssh_exec",
  "parameters": {"command": "hostname"}
}
```

## Run a local memory server

Use Python 3.11–3.13 and a private Qdrant instance. This example creates a loopback-only test database. For continued use, configure persistent storage and independent recovery before collecting real sessions.

```bash
docker run --rm -d --name memory-demo -p 127.0.0.1:6333:6333 qdrant/qdrant:v1.18.2
python3 -m venv .venv
. .venv/bin/activate
python -m pip install '.[dev]'
export MEMORYBRIDGE_QDRANT_URL=http://127.0.0.1:6333
export MEMORYBRIDGE_HOST=127.0.0.1 MEMORYBRIDGE_PORT=8765
export MEMORYBRIDGE_PUBLIC_MCP_URL=http://127.0.0.1:8765/mcp
export MEMORYBRIDGE_ARCHIVE_DIR="$HOME/.local/share/memorybridge/archive"
export MEMORYBRIDGE_BEARER_TOKENS="$(python -c 'import secrets;print(secrets.token_urlsafe(32))')"
memorybridge-server
```

Configure a Streamable HTTP client at `http://127.0.0.1:8765/mcp` using that bearer value through its secret manager. Start with `memory_status` and `memory_search`. Run `memorybridge-worker` with the same settings for indexing and scheduled snapshots. Stop the disposable database with `docker stop memory-demo` when done.

[.env.example](.env.example) lists supported settings. For Compose, copy it to `.env` and replace every example credential. For a native install, load selected variables via your service manager. Set `MEMORYBRIDGE_EMBED_BASE_URL`, `MEMORYBRIDGE_EMBED_MODEL` and the matching dimension to use vector search. Enable `MEMORY_SEARCH_V2` and run `memorybridge search-index-backfill` to populate the unified index. A token-only setup is useful for local testing. Use [OAuth introspection](docs/SHARED_MCP_OAUTH.md) with explicit subjects and scopes for remote access. All clients on the same deployment share the configured memory collections.

## Enable Device-Bridge

1. Follow the [controller and enrollment guide](packages/device-bridge/README.md) to initialize the relay and enroll a machine. The machine connects outward to a restricted SSH relay account. A public inbound port on the workstation is unnecessary. Keep the relay and any HTTPS enrollment endpoint reachable only by intended clients.
2. For shell access, initialize `memorybridge vault-init` once as the service user. Keep the Vault database and master key outside the source tree and memory archive. Enable the Vault and limit `MEMORYBRIDGE_VAULT_ACL` to the authorized principal and alias. Grant the separate `credentials` scope. Set `DEVICE_BRIDGE_VAULT_CONTAINER` on the controller to the actual API container name if needed. Use `device-bridge vault-register lab-1` for an existing registration.
3. In the private controller state directory, normally `/var/lib/device-bridge-controller`, create `mcp-export.json` and optionally `gui-export.json` as owner-only files. Each takes an `output` absolute path and an optional read-only `group`. Select `catalog.json` for discovery and `gui-registry.json` for desktop access. Make the output directory readable by the server group only. Set `MEMORYBRIDGE_DEVICE_GROUP_ID` to that group’s numeric ID for Compose.
4. On an enrolled machine with an interactive session, enable standard GUI permissions and export the inventories. Use `gui-disable` to revoke desktop access independently.

```bash
device-bridge status lab-1
device-bridge gui-enable lab-1 --permission-mode standard
device-bridge gui-status lab-1
device-bridge export-mcp-catalog
device-bridge export-gui-registry
```

Configure the host running MemoryBridge before starting it. Mount the registry directory read-only in containers.

```dotenv
MEMORYBRIDGE_DEVICE_CATALOG_PATH=/var/lib/device-bridge-mcp/catalog.json
MEMORYBRIDGE_DEVICE_GUI_REGISTRY_PATH=/var/lib/device-bridge-mcp/gui-registry.json
MEMORYBRIDGE_VAULT_ENABLED=true
MEMORYBRIDGE_VAULT_REQUIRED_SCOPE=credentials
MEMORYBRIDGE_VAULT_ACL=demo-operator=device-lab-1-linux
```

The GUI registry contains connection secrets. Its permissions are independent of the key-free catalog. Only expose desktop tools to trusted clients. Screenshots and command output can include private material.

## Living Truth and recovery

- Use `memorybridge-daily-summary --dry-run` to review the selected sources. Configure model routing in [the summary example](deploy/memorybridge-daily-summary.env.example). `MEMORYBRIDGE_ENTITY_HINTS` supplies spellings to the summary and consolidation prompts.
- `memorybridge consolidate-facts --dry-run` previews proposed facts. Consolidation verifies evidence against the source. Higher-authority observations supersede stale statements and keep the previous versions.
- For automatic grounding, point `MEMORYBRIDGE_GROUNDING_FILE` at a local JSON array such as `[{"fact_key":"infra.lab.host","domain":"infra","statement":"The build host is lab-1."}]`. Use a regular file owned by the service account or root, mode `0600`. `memorybridge ground-reality --no-local-files` imports those observations without updating agent documents. The daily job can also refresh `LIVE_FACTS.md` and `AGENTS.md`. Without an observation file this import is idle.
- Review [source backups](docs/BACKUP_RECOVERY_RUNBOOK.md), [upload scope](docs/RAW_UPLOAD_SCOPE_INVARIANT.md) and [isolated recovery](docs/ENCRYPTED_RECOVERY_PROCEDURE.md). For encrypted CloudDrive2 uploads configure `MEMORYBRIDGE_BACKUP_ENCRYPTION=age` and `MEMORYBRIDGE_BACKUP_AGE_IDENTITY`. Keep a separate recovery key. Verify snapshots and replay into an isolated database before relying on the result.

For optional backup jobs, set `MEMORYBRIDGE_BACKUP_CLOUD_CONTAINER` to your container name and `MEMORYBRIDGE_BACKUP_REMOTE_ROOT` to a directory inside it. The sample uses `archive-drive` and `/CloudDrive/memorybridge-archive`. Confirm these values and the upload policy before installing the timer.

## Integrations and tests

[Codex](integrations/codex/) · [Claude Code](integrations/claude-code/) · [DeepSeek Harness](integrations/dsh/) · [OpenClaw](integrations/openclaw/) · [Hermes](integrations/hermes/) · [ChatGPT](integrations/chatgpt/) · [Antigravity transcript import](memorybridge/daily_summary.py). Pair with [agent-web](https://github.com/Shermanxwz/agent-web) or aggregate tools with [mcp-gateway](https://github.com/Shermanxwz/mcp-gateway).

```bash
python -m pytest -ra tests/
ruff check memorybridge scripts tests
(cd packages/device-bridge && python -m pytest -ra tests/)
```

Use a disposable Qdrant for `MEMORYBRIDGE_E2E_QDRANT_URL`. The [hosted CI workflow](.github/workflows/ci.yml) shows how to exercise native SSH, PowerShell, and the pinned GUI driver.
