# MemoryBridge

**同一个 MCP 服务，让 AI 记住项目决策，也能接入自己的 Windows 与 Linux 设备，查看屏幕、操作桌面、执行命令。**

[English](README.md) · [设备接入手册](packages/device-bridge/README.md) · [系统架构](ARCHITECTURE.md) · [隐私说明](PRIVACY.md) · [MIT](LICENSE)

例如，昨天在笔记本上讨论了一次部署，今天可以在手机上让助手找回当时确认的版本和目标机器。助手通过设备目录定位工作站，确认在线状态，读取窗口和界面元素，必要时返回一张原生截图。需要命令行检查时，用凭据别名调用授权设备。整个过程不需要把密码或 SSH 私钥贴给模型。

| 本地优先的长期记忆与 Living Truth | 跨设备连接与多模态桌面控制 |
| --- | --- |
| 本地队列承接离线记录。Qdrant 保存原始记录和索引，向量与词法检索互补，嵌入服务暂时不可用时仍能查找内容。 | Windows、Linux 主动建立反向 SSH 隧道。设备端监听限制在回环地址，无需向公网开放桌面或 SSH 端口。 |
| 每日摘要提取项目进展，从原始证据中整合长期事实。新事实取代旧事实时，仍可追溯历史版本。 | Credential Vault 加密保存登录材料。经授权的 `credential_use` 按别名调用连接器，模型只接收操作结果。 |
| 支持本机快照、可选的 age 加密 CloudDrive 归档、独立恢复验证和索引重建。 | 在选定机器启用固定版本的 cua-driver。用 `device_gui_*` 看图、读控件树、查询可用动作，再由设备策略决定能执行什么。 |

## 一次远程桌面检查

假设设备名为 `lab-1`，要检查它的构建窗口。

1. 调用 `device_bridge_list` 找到完整设备名，用 `device_bridge_usage` 查看平台、命令语法和凭据别名。目录只代表已登记。
2. 用 `device_gui_list` 探测连接。调用 `device_gui_state`，传入 `{"device_name":"lab-1"}`，找到对应窗口的 `window_id`。
3. 调用 `device_gui_screenshot` 并指定窗口，获取原生 MCP 图像。设置 `include_accessibility_tree` 可以同时读取可访问性树。
4. 用 `device_gui_tools` 获取该设备允许的操作和参数，再以 `device_gui_call` 执行其中一项。操作后重新读取界面确认结果。需要查看或重置连接时用 `device_gui_session`。
5. 如需核对 Linux 主机名，把 `device_bridge_usage` 返回的别名传给 `credential_use`。以下示例只请求主机名。

```json
{
  "alias": "device-lab-1-linux",
  "connector": "ssh_exec",
  "parameters": {"command": "hostname"}
}
```

Vault 根据授权主体、别名、连接器和有效期检查请求。SSH 适配器核对已登记的主机公钥，限制输出大小并对已知凭据脱敏。截图和命令输出可能包含业务内容，应按需选择窗口和操作范围。

## 先运行本机记忆服务

准备 Python 3.11–3.13、Docker 和私有 Qdrant。下面启动的数据库用于演示，停止后会清除容器数据。正式使用前请配置持久卷和独立的恢复目录。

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

在客户端的凭据管理器中配置刚生成的 Bearer 令牌，使用 Streamable HTTP 连接 `http://127.0.0.1:8765/mcp`，先试 `memory_status` 与 `memory_search`。另开同一配置的进程运行 `memorybridge-worker` 处理索引和定时快照。结束演示时执行 `docker stop memory-demo`。

[环境变量模板](.env.example)列出了检索、队列和身份验证配置。使用 Compose 时复制到 `.env`，替换所有凭据示例。原生部署由服务管理器加载所需的环境变量。向量检索需要配置嵌入地址、模型和维度。启用 `MEMORY_SEARCH_V2` 后可运行 `memorybridge search-index-backfill` 建立统一索引。远程接入推荐按[共享 OAuth 指南](docs/SHARED_MCP_OAUTH.md)设置授权主体和作用域。同一部署的记忆集合由获准的客户端共享。

## 将 Device-Bridge 接到同一服务

**设备接入。** 按[完整接入手册](packages/device-bridge/README.md)设置 Linux 控制端、中继账号和 HTTPS 引导入口，分别为每台 Windows 或 Linux 设备登记身份。设备主动连接中继，管理密钥留在控制端。控制端本身仍需可达的中继入口。

**凭据库。** 首次以服务账户执行 `memorybridge vault-init`，将数据库和主密钥存放在源码、记忆索引和归档之外。启用 Vault，使用单独的 `credentials` 作用域和最小别名清单。控制端的 `DEVICE_BRIDGE_VAULT_CONTAINER` 指向实际 API 容器名。已登记的设备可运行 `device-bridge vault-register lab-1` 补登记凭据。

**目录与桌面。** 在控制端的私有状态目录（默认 `/var/lib/device-bridge-controller`）创建权限为 `0600` 的 `mcp-export.json` 和可选的 `gui-export.json`。两个文件均支持绝对路径 `output` 和可选读取组 `group`。输出分别使用 `catalog.json` 与 `gui-registry.json`。前者只含设备元数据，后者包含连接凭据，必须限制读权限。容器只读挂载输出目录，Compose 的 `MEMORYBRIDGE_DEVICE_GROUP_ID` 使用该组的数字 ID。

```bash
device-bridge status lab-1
device-bridge gui-enable lab-1 --permission-mode standard
device-bridge gui-status lab-1
device-bridge export-mcp-catalog
device-bridge export-gui-registry
```

在启动 MemoryBridge 之前配置以下参数。将示例中的主体和别名换成自己的授权对象。桌面功能需要可用的交互式会话，可以用 `device-bridge gui-disable lab-1` 单独关闭。

```dotenv
MEMORYBRIDGE_DEVICE_CATALOG_PATH=/var/lib/device-bridge-mcp/catalog.json
MEMORYBRIDGE_DEVICE_GUI_REGISTRY_PATH=/var/lib/device-bridge-mcp/gui-registry.json
MEMORYBRIDGE_VAULT_ENABLED=true
MEMORYBRIDGE_VAULT_REQUIRED_SCOPE=credentials
MEMORYBRIDGE_VAULT_ACL=demo-operator=device-lab-1-linux
```

## 让事实跟上变化

- `memorybridge-daily-summary --dry-run` 可以预览摘要范围。[每日摘要配置](deploy/memorybridge-daily-summary.env.example)支持模型与来源选择，`MEMORYBRIDGE_ENTITY_HINTS` 指定应保留的实体拼写。
- `memorybridge consolidate-facts --dry-run` 预览长期事实。系统核对原文证据，按来源权威等级处理冲突。`memorybridge living-brief` 查看当前摘要。
- 自动校准可使用 `MEMORYBRIDGE_GROUNDING_FILE` 指向本地 JSON 数组，例如 `[{"fact_key":"infra.lab.host","domain":"infra","statement":"构建主机是 lab-1。"}]`。文件由服务账户或 root 持有，建议权限 `0600`。`memorybridge ground-reality --no-local-files` 只导入事实。每日任务也可刷新 `LIVE_FACTS.md` 和 `AGENTS.md`。未指定文件时不会主动采集主机拓扑。
- 配置 `MEMORYBRIDGE_BACKUP_ENCRYPTION=age` 和 `MEMORYBRIDGE_BACKUP_AGE_IDENTITY` 可启用加密云端归档。单独保管恢复密钥，按[上传范围](docs/RAW_UPLOAD_SCOPE_INVARIANT.md)、[备份手册](docs/BACKUP_RECOVERY_RUNBOOK.md)和[隔离恢复流程](docs/ENCRYPTED_RECOVERY_PROCEDURE.md)验证可恢复性。

可选备份任务通过 `MEMORYBRIDGE_BACKUP_CLOUD_CONTAINER` 和 `MEMORYBRIDGE_BACKUP_REMOTE_ROOT` 指定容器及其内部归档目录。示例值为 `archive-drive` 和 `/CloudDrive/memorybridge-archive`。安装定时任务前先核实这两个值和上传授权范围。

## 客户端与测试

[Codex](integrations/codex/) · [Claude Code](integrations/claude-code/) · [Antigravity 会话采集](memorybridge/daily_summary.py) · [DeepSeek Harness](integrations/dsh/) · [OpenClaw](integrations/openclaw/) · [Hermes](integrations/hermes/) · [ChatGPT](integrations/chatgpt/)。可以在 [agent-web](https://github.com/Shermanxwz/agent-web) 里使用，也可通过 [mcp-gateway](https://github.com/Shermanxwz/mcp-gateway) 聚合。

```bash
python -m pytest -ra tests/
ruff check memorybridge scripts tests
(cd packages/device-bridge && python -m pytest -ra tests/)
```

真实数据库测试请把 `MEMORYBRIDGE_E2E_QDRANT_URL` 指向一次性测试实例。[CI 配置](.github/workflows/ci.yml)包含 SSH 回环、Windows PowerShell 和 GUI 驱动验收步骤。
