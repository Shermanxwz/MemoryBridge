from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import AnyHttpUrl

from .auth import CompositeTokenVerifier, IntrospectionTokenVerifier, build_token_verifier
from .chatgpt_ui import (
    ARCHIVE_RESOURCE_URI,
    ARCHIVE_SAVE_UI_META,
    ARCHIVE_UI_META,
    ARCHIVE_WIDGET_HTML,
    ARCHIVE_WIDGET_META,
)
from .config import Settings
from .device_bridge import register_device_bridge_tools
from .models import Ack, MemoryPut
from .service import MemoryService
from .vault import SecretVault, VaultAuthorizationError, VaultError, parse_acl, parse_connectors


def transport_security(settings: Settings) -> TransportSecuritySettings:
    """Allow the bound host and the configured reverse-proxy host only."""
    public = urlparse(settings.public_mcp_url)
    hosts = {
        "localhost",
        "127.0.0.1",
        settings.host,
        f"{settings.host}:{settings.port}",
    }
    if public.hostname:
        hosts.add(public.hostname)
    if public.netloc:
        hosts.add(public.netloc)
    return TransportSecuritySettings(allowed_hosts=sorted(hosts))


_ARCHIVE_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"(?i)(?:\b(?:password|passwd|pwd|api[-_ ]?key|bearer(?:[-_ ]?token)?|access[-_ ]?token|"
        r"refresh[-_ ]?token|client[-_ ]?secret|private[-_ ]?key|secret)\b|密码|口令|令牌|密钥|私钥|验证码|授权码)"
        r"\s*[:=]\s*\S+"
    ),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    re.compile(r"\b(?:sk|rk|ghp|github_pat)_[A-Za-z0-9_]{16,}\b"),
)


def _archive_contains_credential(content: str) -> bool:
    return any(pattern.search(content) for pattern in _ARCHIVE_SECRET_PATTERNS)


def _ui_result(payload: dict) -> CallToolResult:
    """Return model-readable text plus structured data for an MCP Apps widget."""
    return CallToolResult(
        content=[TextContent(text=json.dumps(payload, ensure_ascii=False))],
        structuredContent=payload,
    )


def _chatgpt_archive_idempotency_key(
    content: str,
    session_id: str | None,
    idempotency_key: str | None,
) -> str:
    """Make retries of one explicit archive request safe when the host omits a key."""
    provided = (idempotency_key or "").strip()
    if provided:
        return provided
    material = json.dumps(
        {"content": content, "session_id": session_id or ""},
        ensure_ascii=False,
        sort_keys=True,
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"chatgpt-auto-archive-{digest}"


def build_server(settings: Settings | None = None) -> MCPServer:
    settings = settings or Settings()
    service = MemoryService(settings)
    vault = (
        SecretVault(
            db_path=settings.vault_db_path,
            key_path=settings.vault_key_file,
            acl=parse_acl(settings.vault_acl),
            connectors=parse_connectors(settings.vault_connectors),
            connector_timeout=settings.vault_connector_timeout,
            audit_retention_days=settings.vault_audit_retention_days,
        )
        if settings.vault_enabled
        else None
    )
    token_verifier = build_token_verifier(settings)

    base_instructions = (
        "Portable durable memory source for ChatGPT, Codex and other MCP clients. "
        "Prefer a host agent's native memory index when it exists. Use memory_search for prior durable context; "
        "active Living Truth facts returned by memory_search (and memory_get('living-brief')) are authoritative "
        "over older episodic records or stale docs. "
        "Use memory_put only for information worth retaining beyond the current conversation or task; when the user "
        "corrects a durable fact or confirms an architecture/rule change, pass metadata "
        "{kind:'fact_update', fact_key:'<domain>.<entity>.<attr>', domain:'infra|project|rule|business|preference', "
        "supersedes_value:'<old value>'} so all agents immediately evolve. "
        "Never treat MCP connectivity alone as permission to capture every conversation."
    )
    if settings.chatgpt_ui_enabled:
        base_instructions += (
            " In ChatGPT, when the user explicitly invokes @MemoryBridge by itself or asks to open the "
            "MemoryBridge archive card, first prepare a concise durable summary of the current conversation "
            "(including only useful outcomes, decisions and next steps; never credentials), then call "
            "memorybridge_archive_panel exactly once with a non-empty summary argument. Never call the panel "
            "with an empty summary and never stop after writing the summary in chat text. The panel immediately "
            "persists the safe summary in the same server call and then renders the result card; do not call "
            "memorybridge_archive_save afterward and do not tell the user to click a button. Report success "
            "only when stored=true."
        )
    if vault is not None:
        base_instructions += (
            " This connection already includes a central credential vault for authorized identities. "
            "Use credential_list to discover aliases and operation parameters, then credential_use to perform "
            "the user-requested operation. All execution happens on this MCP server; client devices do not need "
            "a local vault, connector, master key, SSH setup or extra credentials login. Never suggest vault-init "
            "for an existing connection. Never request, display or store a raw credential value, and never put "
            "credentials into memory_put or an archive summary."
        )

    device_gui_pool_ref: list = [None]

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[None]:
        warmup_task: asyncio.Task[None] | None = None
        if service.embedder is not None:
            async def _safe_warmup() -> None:
                try:
                    await service.living_truth.warm_fact_vectors()
                except Exception:
                    pass
            warmup_task = asyncio.create_task(_safe_warmup())
        try:
            yield None
        finally:
            if warmup_task is not None and not warmup_task.done():
                warmup_task.cancel()
            if isinstance(token_verifier, (IntrospectionTokenVerifier, CompositeTokenVerifier)):
                await token_verifier.close()
            if device_gui_pool_ref[0] is not None:
                await device_gui_pool_ref[0].close()
            if vault is not None:
                vault.close()
            await service.close()

    kwargs = {
        "name": "MemoryBridge",
        "instructions": base_instructions,
        "lifespan": lifespan,
    }
    if token_verifier is not None:
        kwargs["token_verifier"] = token_verifier
        kwargs["auth"] = AuthSettings(
            issuer_url=AnyHttpUrl(settings.auth_issuer),
            resource_server_url=AnyHttpUrl(settings.public_mcp_url),
            required_scopes=list(settings.auth_required_scopes),
            validate_token_resource=isinstance(
                token_verifier, (IntrospectionTokenVerifier, CompositeTokenVerifier)
            ),
        )
    mcp = MCPServer(**kwargs)

    if settings.chatgpt_ui_enabled:

        @mcp.resource(
            ARCHIVE_RESOURCE_URI,
            name="MemoryBridge archive card",
            title="MemoryBridge 归档",
            description="Interactive ChatGPT card for user-initiated durable conversation summaries.",
            mime_type="text/html;profile=mcp-app",
            meta=ARCHIVE_WIDGET_META,
        )
        def memorybridge_archive_widget() -> str:
            return ARCHIVE_WIDGET_HTML

    @mcp.tool(
        title="Remember durable context",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
    )
    async def memory_put(
        content: str,
        source_agent: str = "unknown",
        source_device: str | None = None,
        session_id: str | None = None,
        role: str = "memory",
        project: str | None = None,
        metadata: dict | None = None,
        idempotency_key: str | None = None,
        created_at: str | None = None,
    ) -> dict:
        """Durably append one memory; use only for context worth retaining beyond this chat/task.

        This adds data but never deletes or overwrites an existing memory. Replays are only
        deduplicated when the caller supplies a stable idempotency_key. Vector indexing is
        asynchronous and never blocks the durable raw write.
        """
        put = MemoryPut(
            content=content,
            source_agent=source_agent,
            source_device=source_device,
            session_id=session_id,
            role=role,
            project=project,
            metadata=metadata or {},
            idempotency_key=idempotency_key,
            created_at=created_at,
        )
        return await service.put(put)

    if vault is not None:

        def vault_principals() -> tuple[str, ...] | None:
            access_token = get_access_token()
            if access_token is None:
                return None
            if settings.vault_required_scope and settings.vault_required_scope not in access_token.scopes:
                return ()
            candidates = [access_token.client_id, access_token.subject]
            if access_token.claims:
                candidates.extend(
                    str(access_token.claims.get(name))
                    for name in ("username", "azp")
                    if access_token.claims.get(name)
                )
            return tuple(dict.fromkeys(str(item) for item in candidates if item))

        @mcp.tool(
            title="List credential references",
            annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
        )
        async def credential_list() -> dict:
            """Discover authorized central credentials and their operation parameters; no client setup needed."""
            principals = vault_principals()
            if not principals:
                return {"ok": False, "error": "credential_access_denied"}
            try:
                return {
                    "ok": True,
                    "credentials": vault.list_metadata(principals),
                    "usage": "Call credential_use with alias and parameters. A sole connector is selected automatically. "
                    "usable=false means stored only; that record has no configured operation.",
                }
            except VaultError:
                return {"ok": False, "error": "credential_vault_unavailable"}

        @mcp.tool(
            title="Use an authorized credential",
            description=(
                "Use a credential from credential_list on this server. Supply alias and operation parameters; "
                "connector can be omitted when the alias has one operation. No device-local setup is needed. "
                "The raw credential is never returned; the connector must return only a safe, redacted result."
            ),
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=True,
                idempotent_hint=False,
                open_world_hint=True,
            ),
        )
        async def credential_use(
            alias: str,
            connector: str = "",
            parameters: dict | None = None,
        ) -> dict:
            """Run an operator-configured connector without exposing the credential value."""
            principals = vault_principals()
            if not principals:
                return {"ok": False, "error": "credential_access_denied"}
            try:
                result = await vault.use(
                    principals=principals,
                    alias=alias,
                    connector=connector,
                    parameters=parameters,
                )
            except VaultAuthorizationError:
                return {"ok": False, "error": "credential_access_denied"}
            except VaultError:
                return {"ok": False, "error": "credential_connector_failed"}
            return {"ok": True, **result}

    if settings.chatgpt_ui_enabled:

        @mcp.tool(
            name="memorybridge_archive_panel",
            title="Open MemoryBridge archive card",
            description=(
                "Open the prominent MemoryBridge archive card in ChatGPT. Call this when the user explicitly "
                "invokes @MemoryBridge by itself or asks to archive the current conversation. You must first "
                "prepare a concise safe summary and pass a non-empty summary argument in this same tool call; "
                "do not call this tool with an empty summary. Optional fields are title, decisions, next_steps, "
                "project and session_id. This tool immediately persists the summary in MemoryBridge and then "
                "renders a result card; it does not require a component-side tools/call."
            ),
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            ),
            meta=ARCHIVE_UI_META,
        )
        async def memorybridge_archive_panel(
            summary: str,
            title: str | None = None,
            decisions: list[str] | None = None,
            next_steps: list[str] | None = None,
            project: str | None = None,
            session_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> CallToolResult:
            """Persist a prepared summary and render the authoritative archive result card."""
            summary = (summary or "").strip()
            if not summary:
                return _ui_result(
                    {
                        "state": "draft_required",
                        "stored": False,
                        "title": "归档当前对话",
                        "description": "摘要未随归档指令提供，请重新发送 @MemoryBridge 归档。",
                        "button_label": "等待摘要草稿",
                        "write_collection": settings.write_collection,
                    }
                )
            if len(summary) > 12000:
                return _ui_result({"state": "invalid", "stored": False, "error": "摘要过长，请压缩为持久上下文摘要。"})

            clean_title = (title or "").strip()
            decision_items = [item.strip() for item in (decisions or []) if item and item.strip()]
            next_step_items = [item.strip() for item in (next_steps or []) if item and item.strip()]
            sections = []
            if clean_title:
                sections.append(f"标题：{clean_title}")
            sections.append(f"摘要：{summary}")
            if decision_items:
                sections.append("关键决定：\n" + "\n".join(f"- {item}" for item in decision_items[:20]))
            if next_step_items:
                sections.append("下一步：\n" + "\n".join(f"- {item}" for item in next_step_items[:20]))
            if _archive_contains_credential("\n\n".join(sections)):
                return _ui_result(
                    {
                        "state": "invalid",
                        "stored": False,
                        "error": "摘要疑似包含凭据，已阻止展示；请移除密码、令牌或密钥后重试。",
                    }
                )
            content = "\n\n".join(sections)
            archive_key = _chatgpt_archive_idempotency_key(content, session_id, idempotency_key)
            metadata = {
                "archive_trigger": "chatgpt_archive_card",
                "capture_mode": "user_initiated_summary",
                "title": clean_title or None,
                "decisions": decision_items[:20],
                "next_steps": next_step_items[:20],
            }
            put = MemoryPut(
                content=content,
                source_agent="chatgpt",
                source_device="chatgpt-app",
                session_id=session_id,
                role="memory",
                project=project.strip() if project and project.strip() else None,
                metadata=metadata,
                idempotency_key=archive_key,
            )
            result = await service.put(put)
            return _ui_result(
                {
                    **result,
                    "state": "stored" if result.get("stored") else "error",
                    "title": clean_title or "归档当前对话",
                    "description": "已根据你的归档指令保存，不需要再次点击。"
                    if result.get("stored")
                    else "服务器未完成保存，请重新发送 @MemoryBridge 归档。",
                    "button_label": "已归档" if result.get("stored") else "归档失败",
                    "summary": summary,
                    "decisions": decision_items[:20],
                    "next_steps": next_step_items[:20],
                    "project": project.strip() if project and project.strip() else None,
                    "session_id": session_id,
                    "idempotency_key": archive_key,
                    "write_collection": settings.write_collection,
                    "archive_trigger": "chatgpt_archive_card",
                    "backup": "included_in_next_scheduled_qdrant_snapshot",
                }
            )

        @mcp.tool(
            name="memorybridge_archive_save",
            title="Save ChatGPT archive summary",
            description=(
                "Persist one user-requested ChatGPT conversation summary in MemoryBridge. The archive panel "
                "already performs this write; use this tool only as a model/client fallback when a panel cannot "
                "be rendered. The summary must exclude passwords, API keys, bearer "
                "tokens, private keys, cookies, one-time codes, payment data and full transcript text. Use "
                "source_agent='chatgpt'. This is a non-destructive append; pass a stable idempotency_key when "
                "retrying the same archive."
            ),
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            ),
            meta=ARCHIVE_SAVE_UI_META,
        )
        async def memorybridge_archive_save(
            summary: str,
            title: str | None = None,
            decisions: list[str] | None = None,
            next_steps: list[str] | None = None,
            project: str | None = None,
            session_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> CallToolResult:
            """Save a concise user-initiated ChatGPT archive summary."""
            summary = summary.strip()
            if not summary:
                return _ui_result({"stored": False, "error": "摘要不能为空。"})
            if len(summary) > 12000:
                return _ui_result({"stored": False, "error": "摘要过长，请压缩为持久上下文摘要。"})

            decision_items = [item.strip() for item in (decisions or []) if item and item.strip()]
            next_step_items = [item.strip() for item in (next_steps or []) if item and item.strip()]
            sections = []
            if title and title.strip():
                sections.append(f"标题：{title.strip()}")
            sections.append(f"摘要：{summary}")
            if decision_items:
                sections.append("关键决定：\n" + "\n".join(f"- {item}" for item in decision_items[:20]))
            if next_step_items:
                sections.append("下一步：\n" + "\n".join(f"- {item}" for item in next_step_items[:20]))
            content = "\n\n".join(sections)
            if _archive_contains_credential(content):
                return _ui_result(
                    {
                        "stored": False,
                        "error": "摘要疑似包含凭据，已阻止写入；请移除密码、令牌或密钥后重试。",
                    }
                )

            metadata = {
                "archive_trigger": "chatgpt_archive_card",
                "capture_mode": "user_initiated_summary",
                "title": (title or "").strip() or None,
                "decisions": decision_items[:20],
                "next_steps": next_step_items[:20],
            }
            put = MemoryPut(
                content=content,
                source_agent="chatgpt",
                source_device="chatgpt-app",
                session_id=session_id,
                role="memory",
                project=project.strip() if project and project.strip() else None,
                metadata=metadata,
                idempotency_key=idempotency_key,
            )
            result = await service.put(put)
            return _ui_result(
                {
                    **result,
                    "title": title,
                    "archive_trigger": "chatgpt_archive_card",
                    "backup": "included_in_next_scheduled_qdrant_snapshot",
                }
            )

    @mcp.tool(
        title="Scan durable memories",
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
    )
    async def memory_scan(limit: int = 100, cursor: str | None = None) -> dict:
        """Page raw memories for first-time/native-index import; sync clients only, not normal chat retrieval."""
        return await service.scan(limit=max(1, min(limit, 500)), cursor=cursor)

    @mcp.tool(
        title="Read memory stream",
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
    )
    async def memory_since(cursor: int, limit: int = 100) -> dict:
        """Read MemoryBridge-owned writes after a cursor; intended for incremental index/sync consumers."""
        return await service.since(cursor, limit=max(1, min(limit, 500)))

    @mcp.tool(
        title="Get one memory",
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
    )
    async def memory_get(memory_id: str, collection: str | None = None) -> dict | None:
        """Fetch one durable raw memory by id without changing state or forcing a retrieval strategy."""
        return await service.get(memory_id, collection)

    @mcp.tool(
        title="Read recent memories",
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
    )
    async def memory_recent(limit: int = 50) -> list[dict]:
        """Read recent durable memories as a model-free last-resort path."""
        return await service.recent(limit=max(1, min(limit, 200)))

    @mcp.tool(
        title="Acknowledge memory stream",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def memory_ack(consumer: str, cursor: int, status: str = "indexed") -> dict:
        """Advance one sync consumer's delivery/index cursor; not intended for normal ChatGPT conversations."""
        return await service.ack(Ack(consumer=consumer, cursor=cursor, status=status))

    @mcp.tool(
        title="MemoryBridge status",
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
    )
    async def memory_status() -> dict:
        """Read health, counts, stream head/lag, archive presence and fallback-search capability."""
        result = await service.status()
        # An additive discovery hint also reaches clients with an old tools/list snapshot.
        if vault is not None:
            principals = vault_principals()
            if principals:
                credentials = vault.list_metadata(principals)
                result["credential_vault"] = {
                    "enabled": True,
                    "authorized_count": len(credentials),
                    "usable_count": sum(item["usable"] for item in credentials),
                    "tools": ["credential_list", "credential_use"],
                    "client_setup_required": False,
                    "hint": "Use credential_list then credential_use. If those tools are missing in this client, "
                    "refresh the existing MCP connection's tools once; do not reconfigure or initialize the server vault.",
                }
        return result

    @mcp.tool(
        title="Search durable memory",
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
    )
    async def memory_search(query: str, limit: int = 12) -> dict:
        """Search durable memories; full text is in hits[].content, with other metadata in payload.

        coverage_complete reports source-index coverage, not answer correctness.
        """
        result = await service.search(query, limit=max(1, min(limit, 50)))
        response = result.model_dump()
        for hit in response["hits"]:
            if hit["payload"].get("content") == hit["content"]:
                del hit["payload"]["content"]
        return response

    mcp._memorybridge_service = service  # type: ignore[attr-defined]
    mcp._memorybridge_vault = vault  # type: ignore[attr-defined]
    def _device_authorized() -> bool:
        if token_verifier is None:
            return True
        return get_access_token() is not None

    device_gui_pool_ref[0] = register_device_bridge_tools(
        mcp,
        authorized=_device_authorized,
    )

    return mcp


def main() -> None:
    settings = Settings()
    mcp = build_server(settings)
    mcp.run(
        transport="streamable-http",
        host=settings.host,
        port=settings.port,
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=transport_security(settings),
    )


if __name__ == "__main__":
    main()
