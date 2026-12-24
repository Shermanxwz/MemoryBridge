"""Loopback HTTP MCP client pool and multimodal GUI tool registration for Device-Bridge MCP.

Communicates exclusively over loopback reverse tunnels (127.0.0.1:<gui_port>/mcp)
to pinned MIT cua-driver daemons, returning native MCP ImageContent + TextContent
while enforcing per-device safety policies and response size bounds.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import socket
import time
from collections.abc import Callable
from typing import Any

import httpx
from mcp.server import MCPServer
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations

from .device_gui_registry import GuiRegistryError, read_gui_registry

NAME_RE = re.compile(r"[a-z][a-z0-9-]{1,31}\Z")
TOOL_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,127}\Z")
CUA_PROTOCOL_VERSION = "2025-06-18"
MAX_UPSTREAM_RESPONSE_BYTES = 16 * 1024 * 1024
TOOLS_CACHE_TTL_SEC = 120.0

READONLY_CUA_TOOLS = frozenset({
    "list_apps",
    "list_windows",
    "get_window_state",
    "verify_state",
    "get_screen_size",
    "get_desktop_state",
    "get_cursor_position",
    "get_agent_cursor_state",
    "check_permissions",
    "health_report",
    "get_config",
    "get_accessibility_tree",
    "zoom",
    "page",
    "get_browser_state",
    "get_recording_state",
    "get_session",
    "list_sessions",
    "get_guide",
    "parse_visual_regions",
})


class CuaUpstreamError(RuntimeError):
    def __init__(self, code: str, message: str, *, state: str = "error"):
        super().__init__(message)
        self.code = code
        self.message = message
        self.state = state


def _check_loopback_port_sync(port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


class CuaDeviceSession:
    """Persistent loopback HTTP MCP session for one GUI-enabled device."""

    def __init__(
        self,
        device_name: str,
        gui_port: int,
        token: str,
        *,
        client_factory=None,
    ):
        self.device_name = device_name
        self.gui_port = gui_port
        self._token = token
        self.token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self._client_factory = client_factory
        self._client: httpx.AsyncClient | None = None
        self.session_id: str | None = None
        self.server_info: dict[str, Any] | None = None
        self.tools_cache: list[dict[str, Any]] | None = None
        self.tools_cached_at: float = 0.0
        self._next_id = 1
        self._init_lock = asyncio.Lock()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.gui_port}/mcp"

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            if self._client_factory is not None:
                self._client = self._client_factory(self.device_name, self.gui_port)
            else:
                self._client = httpx.AsyncClient(
                    http2=False,
                    follow_redirects=False,
                    trust_env=False,
                    timeout=httpx.Timeout(connect=5.0, read=90.0, write=30.0, pool=10.0),
                    limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
                )
        return self._client

    async def close(self) -> None:
        self.session_id = None
        self.tools_cache = None
        self.tools_cached_at = 0.0
        if self._client is not None:
            client = self._client
            self._client = None
            await client.aclose()

    async def _post_rpc(
        self,
        payload: dict[str, Any],
        *,
        include_session: bool = True,
        timeout: float = 60.0,
    ) -> tuple[int, str | None, dict[str, Any]]:
        client = self._ensure_client()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self._token}",
            "Mcp-Protocol-Version": CUA_PROTOCOL_VERSION,
        }
        if include_session and self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        try:
            async with client.stream(
                "POST",
                self.url,
                headers=headers,
                content=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
                timeout=timeout,
            ) as resp:
                buf = bytearray()
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    buf.extend(chunk)
                    if len(buf) > MAX_UPSTREAM_RESPONSE_BYTES:
                        raise CuaUpstreamError(
                            "response_too_large",
                            f"Upstream GUI response exceeded {MAX_UPSTREAM_RESPONSE_BYTES} bytes; "
                            "pass a smaller max_image_dimension.",
                        )
                sid = resp.headers.get("mcp-session-id")
                raw = bytes(buf)
                status = resp.status_code
        except CuaUpstreamError:
            raise
        except httpx.TimeoutException:
            raise CuaUpstreamError(
                "gui_timeout",
                f"Device {self.device_name} timed out waiting for cua-driver response.",
                state="tunnel_open_daemon_unreachable",
            ) from None
        except httpx.TransportError:
            listening = True if self._client_factory is not None else await asyncio.to_thread(
                _check_loopback_port_sync, self.gui_port, 1.0
            )
            if not listening:
                raise CuaUpstreamError(
                    "device_gui_offline",
                    f"Device {self.device_name} GUI reverse tunnel is offline (127.0.0.1:{self.gui_port} not listening).",
                    state="offline",
                ) from None
            raise CuaUpstreamError(
                "gui_daemon_unreachable",
                f"Device {self.device_name} GUI tunnel is open, but cua-driver is not responding on its desktop session "
                "(Windows may be at the lock screen or no interactive desktop session is signed in).",
                state="tunnel_open_daemon_unreachable",
            ) from None

        if status == 401:
            raise CuaUpstreamError(
                "gui_auth_failed",
                f"Device {self.device_name} rejected the GUI bearer token; re-run device-bridge gui-enable.",
                state="auth_error",
            )
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            raise CuaUpstreamError(
                "gui_invalid_response",
                f"Device {self.device_name} returned non-JSON HTTP {status}.",
                state="tunnel_open_daemon_unreachable",
            ) from None
        return status, sid, body

    async def ensure_initialized(self, *, force: bool = False) -> dict[str, Any]:
        if self.session_id and not force:
            return {"session_id": self.session_id, "server_info": self.server_info}
        async with self._init_lock:
            if self.session_id and not force:
                return {"session_id": self.session_id, "server_info": self.server_info}
            self.session_id = None
            req_id = self._next_id
            self._next_id += 1
            status, sid, body = await self._post_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": CUA_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "device-bridge-mcp", "version": "1.0.0"},
                    },
                },
                include_session=False,
                timeout=15.0,
            )
            if status != 200 or not isinstance(body, dict) or "result" not in body or not sid:
                err_msg = (body.get("error") or {}).get("message") if isinstance(body, dict) else None
                raise CuaUpstreamError(
                    "gui_initialize_failed",
                    f"Device {self.device_name} failed MCP initialize (HTTP {status}): {err_msg or 'missing session'}",
                    state="tunnel_open_daemon_unreachable",
                )
            self.session_id = sid
            self.server_info = body["result"].get("serverInfo")
            return {"session_id": self.session_id, "server_info": self.server_info}

    async def list_tools(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if (
            not force_refresh
            and self.tools_cache is not None
            and (now - self.tools_cached_at) < TOOLS_CACHE_TTL_SEC
        ):
            return self.tools_cache
        await self.ensure_initialized(force=force_refresh)
        for attempt in range(2):
            req_id = self._next_id
            self._next_id += 1
            status, _, body = await self._post_rpc(
                {"jsonrpc": "2.0", "id": req_id, "method": "tools/list", "params": {}},
                include_session=True,
                timeout=20.0,
            )
            if status in (400, 404) and attempt == 0:
                await self.ensure_initialized(force=True)
                continue
            if status != 200 or not isinstance(body, dict) or "result" not in body:
                err_msg = (body.get("error") or {}).get("message") if isinstance(body, dict) else None
                raise CuaUpstreamError(
                    "gui_tools_list_failed",
                    f"Device {self.device_name} tools/list failed (HTTP {status}): {err_msg or 'unknown error'}",
                )
            tools = body["result"].get("tools")
            if not isinstance(tools, list):
                raise CuaUpstreamError("gui_tools_list_invalid", "Upstream tools/list returned invalid tools array")
            self.tools_cache = [t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)]
            self.tools_cached_at = time.monotonic()
            return self.tools_cache
        raise CuaUpstreamError("gui_tools_list_failed", f"Device {self.device_name} session initialization failed")

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        await self.ensure_initialized()
        for attempt in range(2):
            req_id = self._next_id
            self._next_id += 1
            status, _, body = await self._post_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                },
                include_session=True,
                timeout=90.0,
            )
            # cua-driver's mcp_http.rs rejects missing/unknown Mcp-Session-Id BEFORE
            # dispatching the tool call, so a 400/404 session rejection is safe to re-init once.
            if status in (400, 404) and attempt == 0:
                msg = str(((body.get("error") or {}).get("message")) if isinstance(body, dict) else "").lower()
                if "session" in msg or status == 404:
                    await self.ensure_initialized(force=True)
                    continue
            if not isinstance(body, dict):
                raise CuaUpstreamError("gui_invalid_response", "Invalid JSON-RPC payload from cua-driver")
            if "error" in body and body["error"]:
                err = body["error"]
                raise CuaUpstreamError(
                    f"cua_rpc_{err.get('code', 'error')}",
                    str(err.get("message") or "Upstream cua-driver RPC error"),
                )
            if status != 200 or "result" not in body or not isinstance(body["result"], dict):
                raise CuaUpstreamError("gui_call_failed", f"Upstream cua-driver returned HTTP {status}")
            return body["result"]
        raise CuaUpstreamError("gui_call_failed", f"Device {self.device_name} session could not be established")


class CuaDevicePool:
    def __init__(self, *, client_factory=None):
        self._client_factory = client_factory
        self._sessions: dict[str, CuaDeviceSession] = {}

    async def get(self, device: dict[str, Any]) -> CuaDeviceSession:
        name = device["device_name"]
        port = int(device["gui_port"])
        token = device["token"]
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        existing = self._sessions.get(name)
        if existing is not None:
            if existing.gui_port == port and existing.token_hash == token_hash:
                return existing
            await existing.close()
        session = CuaDeviceSession(name, port, token, client_factory=self._client_factory)
        self._sessions[name] = session
        return session

    async def reset(self, device_name: str) -> bool:
        existing = self._sessions.pop(device_name, None)
        if existing is not None:
            await existing.close()
            return True
        return False

    async def close_all(self) -> None:
        sessions = list(self._sessions.values())
        self._sessions.clear()
        for session in sessions:
            await session.close()


def json_tool_result(payload: dict[str, Any], *, is_error: bool = False) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))],
        is_error=is_error,
    )


def convert_upstream_result(device_name: str, tool_name: str, raw: dict[str, Any]) -> CallToolResult:
    """Convert raw cua-driver MCP tool output into native SDK ImageContent + TextContent blocks."""
    raw_content = raw.get("content")
    blocks: list[TextContent | ImageContent] = []
    if isinstance(raw_content, list):
        for item in raw_content:
            if not isinstance(item, dict):
                blocks.append(TextContent(type="text", text=str(item)))
                continue
            kind = item.get("type")
            if kind == "image" and isinstance(item.get("data"), str) and item["data"]:
                mime = item.get("mimeType") or item.get("mime_type") or "image/png"
                if not isinstance(mime, str) or not mime.startswith("image/"):
                    mime = "image/png"
                blocks.append(ImageContent(type="image", data=item["data"], mime_type=mime))
            elif kind == "text" and isinstance(item.get("text"), str):
                blocks.append(TextContent(type="text", text=item["text"]))
            else:
                blocks.append(TextContent(type="text", text=json.dumps(item, ensure_ascii=False)))
    if not blocks:
        blocks.append(TextContent(
            type="text",
            text=json.dumps({"ok": not bool(raw.get("isError")), "device": device_name, "tool": tool_name}, ensure_ascii=False),
        ))
    return CallToolResult(content=blocks, is_error=bool(raw.get("isError")))


def register_gui_tools(
    server: MCPServer,
    *,
    registry_path,
    authorized: Callable[[], bool],
    pool: CuaDevicePool,
) -> None:
    """Register the 6 native-multimodal Device-Bridge GUI tools on a unified MCPServer."""

    def load_registry() -> tuple[dict[str, Any] | None, CallToolResult | None]:
        try:
            return read_gui_registry(registry_path), None
        except GuiRegistryError as err:
            return None, json_tool_result(
                {
                    "ok": False,
                    "error": str(err),
                    "message": "Device-Bridge GUI registry is unavailable; run device-bridge export-gui-registry.",
                },
                is_error=True,
            )

    def select_device(device_name: str) -> tuple[dict[str, Any] | None, CallToolResult | None]:
        if not authorized():
            return None, json_tool_result({"ok": False, "error": "device_access_denied"}, is_error=True)
        if not isinstance(device_name, str) or not NAME_RE.fullmatch(device_name):
            return None, json_tool_result({"ok": False, "error": "invalid_device_name"}, is_error=True)
        reg, err = load_registry()
        if err is not None:
            return None, err
        device = next((row for row in reg["devices"] if row["device_name"] == device_name), None)
        if device is None:
            return None, json_tool_result(
                {
                    "ok": False,
                    "error": "gui_not_enabled_for_device",
                    "device_name": device_name,
                    "message": "Device is unknown or does not have GUI enabled yet. Run device_bridge_list or device_gui_list first.",
                },
                is_error=True,
            )
        return device, None

    ro_annotations = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    act_annotations = ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    )

    @server.tool(title="List GUI-enabled Device-Bridge computers", annotations=ro_annotations)
    async def device_gui_list(query: str = "", platform: str = "", check_live: bool = True) -> CallToolResult:
        """List enrolled computers with GUI (cua-driver) enabled and optionally probe live online status."""
        if not authorized():
            return json_tool_result({"ok": False, "error": "device_access_denied"}, is_error=True)
        if len(query) > 100 or any(ord(c) < 32 for c in query):
            return json_tool_result({"ok": False, "error": "invalid_query"}, is_error=True)
        platform = platform.strip().casefold()
        if platform not in {"", "windows", "linux"}:
            return json_tool_result({"ok": False, "error": "invalid_platform"}, is_error=True)
        reg, err = load_registry()
        if err is not None:
            return err
        q = query.strip().casefold()
        matched = [
            row for row in reg["devices"]
            if (not platform or row["platform"] == platform)
            and (not q or q in row["device_name"].casefold())
        ]

        async def inspect_row(row: dict[str, Any]) -> dict[str, Any]:
            public_row: dict[str, Any] = {
                "device_name": row["device_name"],
                "platform": row["platform"],
                "permission_mode": row["permission_mode"],
                "cua_version": row["cua_version"],
                "blocked_tools": row["blocked_tools"],
            }
            if not check_live:
                public_row["connection_state"] = "not_checked"
                return public_row
            try:
                sess = await pool.get(row)
                info = await sess.ensure_initialized()
                public_row["connection_state"] = "online"
                public_row["server_info"] = info.get("server_info")
            except CuaUpstreamError as up_err:
                public_row["connection_state"] = up_err.state
                public_row["error"] = up_err.code
                public_row["message"] = up_err.message
            return public_row

        devices = list(await asyncio.gather(*(inspect_row(r) for r in matched)))
        return json_tool_result({
            "ok": True,
            "provider": "Device-Bridge",
            "generated_at": reg["generated_at"],
            "devices": devices,
            "note": (
                "No devices currently have GUI enabled; run `device-bridge gui-enable <device_name>` on the controller."
                if not devices and not q and not platform else
                "Use device_gui_screenshot, device_gui_state, device_gui_tools, or device_gui_call with an online device_name."
            ),
        })

    @server.tool(title="Inspect live cua-driver tools on a device", annotations=ro_annotations)
    async def device_gui_tools(device_name: str, query: str = "", refresh: bool = False) -> CallToolResult:
        """List allowlisted live cua-driver tools and JSON schemas available on one GUI-enabled device."""
        device, err = select_device(device_name)
        if err is not None:
            return err
        if len(query) > 100 or any(ord(c) < 32 for c in query):
            return json_tool_result({"ok": False, "error": "invalid_query"}, is_error=True)
        blocked = set(device["blocked_tools"])
        try:
            sess = await pool.get(device)
            raw_tools = await sess.list_tools(force_refresh=bool(refresh))
        except CuaUpstreamError as up_err:
            return json_tool_result(
                {"ok": False, "device_name": device_name, "connection_state": up_err.state,
                 "error": up_err.code, "message": up_err.message},
                is_error=True,
            )
        terms = [t for t in re.split(r"[\s._/-]+", query.strip().casefold()) if t]
        filtered = []
        for tool in raw_tools:
            tname = tool["name"]
            if tname in blocked:
                continue
            hay = f"{tname} {tool.get('description', '')}".casefold()
            if terms and not all(term in hay for term in terms):
                continue
            filtered.append({
                "name": tname,
                "description": str(tool.get("description") or "")[:360],
                "inputSchema": tool.get("inputSchema") or {"type": "object", "properties": {}},
                "read_only": tname in READONLY_CUA_TOOLS,
            })
        return json_tool_result({
            "ok": True,
            "device_name": device_name,
            "platform": device["platform"],
            "cua_version": device["cua_version"],
            "permission_mode": device["permission_mode"],
            "blocked_tools": sorted(blocked),
            "total_allowed": len(filtered),
            "tools": filtered,
        })

    @server.tool(title="Capture desktop or window screenshot (native image)", annotations=ro_annotations)
    async def device_gui_screenshot(
        device_name: str,
        window_id: int | None = None,
        pid: int | None = None,
        max_image_dimension: int = 1600,
        include_accessibility_tree: bool = False,
        session: str = "",
    ) -> CallToolResult:
        """Capture the desktop (get_desktop_state) or one target window (get_window_state) as a native MCP image."""
        device, err = select_device(device_name)
        if err is not None:
            return err
        if type(max_image_dimension) is not int or not 0 <= max_image_dimension <= 8192:
            return json_tool_result({"ok": False, "error": "invalid_max_image_dimension"}, is_error=True)
        args: dict[str, Any] = {}
        if max_image_dimension > 0:
            args["max_image_dimension"] = max_image_dimension
        if session:
            args["session"] = session
        if window_id is not None or pid is not None:
            tool_name = "get_window_state"
            args["include_screenshot"] = True
            args["include_accessibility_tree"] = bool(include_accessibility_tree)
            if window_id is not None:
                args["window_id"] = int(window_id)
            if pid is not None:
                args["pid"] = int(pid)
        else:
            tool_name = "get_desktop_state"
        if tool_name in set(device["blocked_tools"]):
            return json_tool_result({"ok": False, "error": "tool_blocked", "tool": tool_name}, is_error=True)
        try:
            sess = await pool.get(device)
            raw = await sess.call_tool(tool_name, args)
            return convert_upstream_result(device_name, tool_name, raw)
        except CuaUpstreamError as up_err:
            return json_tool_result(
                {"ok": False, "device_name": device_name, "tool": tool_name,
                 "connection_state": up_err.state, "error": up_err.code, "message": up_err.message},
                is_error=True,
            )

    @server.tool(title="Inspect windows or accessibility UI tree", annotations=ro_annotations)
    async def device_gui_state(
        device_name: str,
        app: str = "",
        pid: int | None = None,
        window_id: int | None = None,
        on_screen_only: bool = True,
        include_screenshot: bool = False,
        max_elements: int = 250,
        session: str = "",
    ) -> CallToolResult:
        """List open windows (list_windows) or walk a specific window's accessibility tree (get_window_state)."""
        device, err = select_device(device_name)
        if err is not None:
            return err
        args: dict[str, Any] = {}
        if session:
            args["session"] = session
        if window_id is not None or (pid is not None and not app):
            tool_name = "get_window_state"
            args["include_accessibility_tree"] = True
            args["include_screenshot"] = bool(include_screenshot)
            if type(max_elements) is int and 1 <= max_elements <= 5000:
                args["max_elements"] = max_elements
            if window_id is not None:
                args["window_id"] = int(window_id)
            if pid is not None:
                args["pid"] = int(pid)
        else:
            tool_name = "list_windows"
            args["on_screen_only"] = bool(on_screen_only)
            if app:
                args["app"] = app
            if pid is not None:
                args["pid"] = int(pid)
        if tool_name in set(device["blocked_tools"]):
            return json_tool_result({"ok": False, "error": "tool_blocked", "tool": tool_name}, is_error=True)
        try:
            sess = await pool.get(device)
            raw = await sess.call_tool(tool_name, args)
            return convert_upstream_result(device_name, tool_name, raw)
        except CuaUpstreamError as up_err:
            return json_tool_result(
                {"ok": False, "device_name": device_name, "tool": tool_name,
                 "connection_state": up_err.state, "error": up_err.code, "message": up_err.message},
                is_error=True,
            )

    @server.tool(title="Invoke an allowlisted cua-driver GUI tool on a device", annotations=act_annotations)
    async def device_gui_call(
        device_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> CallToolResult:
        """Execute any allowlisted cua-driver tool on device_name and return native MCP ImageContent + TextContent."""
        device, err = select_device(device_name)
        if err is not None:
            return err
        if not isinstance(tool_name, str) or not TOOL_NAME_RE.fullmatch(tool_name):
            return json_tool_result({"ok": False, "error": "invalid_tool_name"}, is_error=True)
        if tool_name in set(device["blocked_tools"]):
            return json_tool_result(
                {
                    "ok": False,
                    "error": "tool_blocked_by_policy",
                    "device_name": device_name,
                    "tool_name": tool_name,
                    "message": f"Tool '{tool_name}' is blocked by Device-Bridge GUI safety policy on {device_name}.",
                },
                is_error=True,
            )
        if arguments is None:
            args = {}
        elif isinstance(arguments, dict):
            args = arguments
        else:
            return json_tool_result({"ok": False, "error": "arguments_must_be_object"}, is_error=True)
        try:
            sess = await pool.get(device)
            raw = await sess.call_tool(tool_name, args)
            return convert_upstream_result(device_name, tool_name, raw)
        except CuaUpstreamError as up_err:
            return json_tool_result(
                {"ok": False, "device_name": device_name, "tool_name": tool_name,
                 "connection_state": up_err.state, "error": up_err.code, "message": up_err.message},
                is_error=True,
            )

    @server.tool(title="Check or reset a device's GUI MCP session", annotations=ro_annotations)
    async def device_gui_session(device_name: str, action: str = "status") -> CallToolResult:
        """Check live GUI health_report/session status or reset the loopback HTTP MCP session for one device."""
        device, err = select_device(device_name)
        if err is not None:
            return err
        action = action.strip().casefold()
        if action not in {"status", "reset"}:
            return json_tool_result({"ok": False, "error": "invalid_action", "allowed": ["status", "reset"]}, is_error=True)
        if action == "reset":
            existed = await pool.reset(device_name)
            return json_tool_result({
                "ok": True,
                "device_name": device_name,
                "action": "reset",
                "previous_session_closed": existed,
            })
        try:
            sess = await pool.get(device)
            info = await sess.ensure_initialized()
            tools = await sess.list_tools()
            health = None
            if "health_report" not in set(device["blocked_tools"]):
                try:
                    raw_h = await sess.call_tool("health_report", {})
                    health = [
                        b.get("text") for b in (raw_h.get("content") or [])
                        if isinstance(b, dict) and b.get("type") == "text"
                    ]
                except CuaUpstreamError:
                    health = None
            return json_tool_result({
                "ok": True,
                "device_name": device_name,
                "platform": device["platform"],
                "connection_state": "online",
                "permission_mode": device["permission_mode"],
                "cua_version": device["cua_version"],
                "server_info": info.get("server_info"),
                "allowed_tool_count": sum(1 for t in tools if t["name"] not in set(device["blocked_tools"])),
                "blocked_tools": device["blocked_tools"],
                "health_report": health,
            })
        except CuaUpstreamError as up_err:
            return json_tool_result(
                {"ok": False, "device_name": device_name, "connection_state": up_err.state,
                 "error": up_err.code, "message": up_err.message},
                is_error=True,
            )
