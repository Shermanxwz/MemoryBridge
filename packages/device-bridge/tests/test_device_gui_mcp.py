"""Authenticated wire & multimodal E2E tests for unified Device-Bridge MCP (discovery + GUI)."""
from __future__ import annotations

import base64
import json
import os
import secrets
import socket
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs

try:
    import httpx
    import device_mcp_server as unified_mcp
except ImportError:
    unified_mcp = None

# Minimal valid 1x1 PNG (67 bytes) for multimodal ImageContent wire verification.
TINY_PNG_B64 = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89\x00\x00\x00\x0cIDATx\x9cc```\x00\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")


def unified_config_values(catalog_path: Path, registry_path: Path) -> dict:
    return {
        "public_url": "https://devices.example.test/device-bridge/mcp",
        "issuer": "https://login.example.test/realm",
        "introspection_endpoint": "https://login.example.test/realm/introspect",
        "introspection_client_id": "device-bridge-resource-server",
        "introspection_client_secret": "test-unified",
        "allowed_subjects": ["owner"],
        "catalog_path": str(catalog_path),
        "gui_registry_path": str(registry_path),
    }


class MockCuaDaemon:
    """Simulates cua-driver's authenticated loopback Streamable-HTTP MCP server."""

    def __init__(self, token: str):
        self.token = token
        self.valid_sessions: set[str] = set()
        self.calls: list[dict] = []
        self.fail_next_with_404 = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("origin") is not None:
            return httpx.Response(403, json={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Forbidden origin"}})
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Unauthorized"}})
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            sid = "sess-" + secrets.token_hex(6)
            self.valid_sessions.add(sid)
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": sid},
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "serverInfo": {"name": "cua-driver", "version": "0.71.1"},
                        "capabilities": {"tools": {}},
                    },
                },
            )
        sid = request.headers.get("mcp-session-id")
        if self.fail_next_with_404:
            self.fail_next_with_404 = False
            self.valid_sessions.discard(sid or "")
            return httpx.Response(404, json={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Unknown MCP session"}})
        if not sid or sid not in self.valid_sessions:
            return httpx.Response(404, json={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Unknown MCP session"}})

        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {"name": "get_desktop_state", "description": "Capture desktop PNG", "inputSchema": {"type": "object", "properties": {}}},
                            {"name": "get_window_state", "description": "Capture window state and PNG", "inputSchema": {"type": "object", "properties": {}}},
                            {"name": "list_windows", "description": "List open windows", "inputSchema": {"type": "object", "properties": {}}},
                            {"name": "click", "description": "Click coordinates", "inputSchema": {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}}}},
                            {"name": "health_report", "description": "Driver health diagnostics", "inputSchema": {"type": "object", "properties": {}}},
                            {"name": "install_extension", "description": "Install perception extension", "inputSchema": {"type": "object", "properties": {}}},
                            {"name": "run_script", "description": "Run local script", "inputSchema": {"type": "object", "properties": {}}},
                        ]
                    },
                },
            )
        if method == "tools/call":
            params = body.get("params") or {}
            tname = params.get("name")
            targs = params.get("arguments") or {}
            self.calls.append({"name": tname, "arguments": targs})
            if tname in ("get_desktop_state", "get_window_state"):
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {"type": "text", "text": json.dumps({"tool": tname, "width": 1920, "height": 1080, "args": targs})},
                                {"type": "image", "data": TINY_PNG_B64, "mimeType": "image/png"},
                            ],
                            "isError": False,
                        },
                    },
                )
            if tname == "list_windows":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps({"windows": [{"window_id": 42, "app": "Edge", "title": "Home"}]})}],
                            "isError": False,
                        },
                    },
                )
            if tname == "click":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {"type": "text", "text": f"Clicked ({targs.get('x')}, {targs.get('y')})"},
                                {"type": "image", "data": TINY_PNG_B64, "mimeType": "image/png"},
                            ],
                            "isError": False,
                        },
                    },
                )
            if tname == "health_report":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": "status: healthy"}],
                            "isError": False,
                        },
                    },
                )
        return httpx.Response(400, json={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unknown method"}})


@unittest.skipIf(unified_mcp is None, "Install requirements-mcp.txt to test unified Device-Bridge MCP")
class UnifiedConfigTests(unittest.TestCase):
    def test_valid_unified_config_hides_secret_and_rejects_relative_gui_registry(self):
        cfg = unified_mcp.Config.from_mapping(
            unified_config_values(Path("/var/lib/device-bridge-mcp/catalog.json"), Path("/var/lib/device-bridge-mcp/gui-registry.json"))
        )
        self.assertEqual((cfg.host, cfg.port), ("127.0.0.1", 18767))
        self.assertEqual(cfg.gui_registry_path, Path("/var/lib/device-bridge-mcp/gui-registry.json"))
        self.assertNotIn("test-unified", repr(cfg))
        with self.assertRaises(ValueError):
            unified_mcp.Config.from_mapping({
                **unified_config_values(Path("/test/catalog.json"), Path("/test/gui-registry.json")),
                "gui_registry_path": "relative.json",
            })


@unittest.skipIf(unified_mcp is None, "Install requirements-mcp.txt to test unified Device-Bridge MCP")
class UnifiedDeviceBridgeMCPWireTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.catalog_path = Path(self.tmp.name) / "catalog.json"
        self.registry_path = Path(self.tmp.name) / "gui-registry.json"
        self.device_token = secrets.token_hex(32)
        self.daemon = MockCuaDaemon(self.device_token)

        self.catalog_path.write_text(json.dumps({
            "schema_version": 1,
            "generated_at": "2026-12-02T00:00:00+00:00",
            "devices": [
                {
                    "device_name": "windows-offline",
                    "platform": "windows",
                    "credential_alias": "device-windows-offline-windows",
                    "command_shell": "cmd.exe",
                    "admin_access": True,
                },
                {
                    "device_name": "windows-pilot",
                    "platform": "windows",
                    "credential_alias": "device-windows-pilot-windows",
                    "command_shell": "cmd.exe",
                    "admin_access": True,
                },
            ],
        }), encoding="utf-8")

        self.registry_path.write_text(json.dumps({
            "schema_version": 1,
            "generated_at": "2026-12-02T00:00:00+00:00",
            "devices": [
                {
                    "device_name": "windows-pilot",
                    "platform": "windows",
                    "gui_port": 23501,
                    "local_port": 22123,
                    "token": self.device_token,
                    "permission_mode": "standard",
                    "cua_version": "0.71.1",
                    "blocked_tools": ["check_for_update", "install_extension", "install_ffmpeg", "run_script", "set_config"],
                }
            ],
        }), encoding="utf-8")
        self.registry_path.chmod(0o600)

        self.config = unified_mcp.Config.from_mapping(unified_config_values(self.catalog_path, self.registry_path))
        self.oauth_payload = {
            "active": True,
            "iss": self.config.issuer,
            "aud": [self.config.public_url],
            "scope": "devices offline_access",
            "sub": "owner",
            "client_id": "test-client",
            "exp": int(time.time()) + 3600,
        }

        async def oauth_handler(request: httpx.Request) -> httpx.Response:
            token = parse_qs(request.content.decode()).get("token", [""])[0]
            if token == "wrong-scope-token":
                return httpx.Response(200, json={**self.oauth_payload, "scope": "memory"})
            if token != "valid-devices-token":
                return httpx.Response(200, json={"active": False})
            return httpx.Response(200, json=self.oauth_payload)

        self.introspection_client = httpx.AsyncClient(transport=httpx.MockTransport(oauth_handler))
        self.verifier = unified_mcp.IntrospectionVerifier(self.config, client=self.introspection_client)

        def make_upstream_client(_device_name: str, _gui_port: int) -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=httpx.MockTransport(self.daemon.handler))

        self.app = unified_mcp.create_app(
            self.config,
            verifier=self.verifier,
            upstream_client_factory=make_upstream_client,
        )

    async def asyncTearDown(self):
        await self.introspection_client.aclose()
        self.tmp.cleanup()

    async def _rpc(self, client: httpx.AsyncClient, method: str, params: dict, *, token: str | None = "valid-devices-token") -> httpx.Response:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return await client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )

    async def test_oauth_auth_and_scope_isolation(self):
        async with self.app.router.lifespan_context(self.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url="https://devices.example.test",
            ) as client:
                unauth = await self._rpc(client, "tools/list", {}, token=None)
                self.assertEqual(unauth.status_code, 401)
                wrong_scope = await self._rpc(client, "tools/list", {}, token="wrong-scope-token")
                self.assertEqual(wrong_scope.status_code, 401)
                meta = await client.get("/.well-known/oauth-protected-resource/device-bridge/mcp")
                self.assertEqual(meta.status_code, 200)
                self.assertEqual(meta.json()["scopes_supported"], ["devices"])

    async def test_unified_8_tools_discovery_enrichment_multimodal_and_policy(self):
        async with self.app.router.lifespan_context(self.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url="https://devices.example.test",
            ) as client:
                # 1) tools/list exposes all 8 unified tools
                tl = await self._rpc(client, "tools/list", {})
                self.assertEqual(tl.status_code, 200)
                tool_names = {t["name"] for t in tl.json()["result"]["tools"]}
                self.assertEqual(
                    tool_names,
                    {
                        "device_bridge_list",
                        "device_bridge_usage",
                        "device_gui_list",
                        "device_gui_tools",
                        "device_gui_screenshot",
                        "device_gui_state",
                        "device_gui_call",
                        "device_gui_session",
                    },
                )

                # 2) device_bridge_list includes ALL enrolled devices + non-secret gui_enabled flags (no token!)
                all_devs = await self._rpc(client, "tools/call", {"name": "device_bridge_list", "arguments": {}})
                all_text = all_devs.json()["result"]["content"][0]["text"]
                self.assertNotIn(self.device_token, all_text)
                by_name = {d["device_name"]: d for d in json.loads(all_text)["devices"]}
                self.assertTrue(by_name["windows-pilot"]["gui_enabled"])
                self.assertEqual(by_name["windows-pilot"]["gui_cua_version"], "0.71.1")
                self.assertFalse(by_name["windows-offline"]["gui_enabled"])

                # 3) device_bridge_usage returns BOTH MemoryBridge SSH guide and GUI guide
                usage = await self._rpc(client, "tools/call", {"name": "device_bridge_usage", "arguments": {"device_name": "windows-pilot"}})
                usage_data = json.loads(usage.json()["result"]["content"][0]["text"])
                self.assertEqual(usage_data["memorybridge_call_example"]["arguments"]["alias"], "device-windows-pilot-windows")
                self.assertTrue(usage_data["gui_enabled"])
                self.assertIn("device_gui_screenshot", usage_data["gui_usage"])

                # 4) device_gui_list probes online status and never leaks token
                listed = await self._rpc(client, "tools/call", {"name": "device_gui_list", "arguments": {"check_live": True}})
                list_text = listed.json()["result"]["content"][0]["text"]
                self.assertNotIn(self.device_token, list_text)
                self.assertEqual(json.loads(list_text)["devices"][0]["connection_state"], "online")

                # 5) device_gui_tools strips blocked tools
                tools_resp = await self._rpc(client, "tools/call", {"name": "device_gui_tools", "arguments": {"device_name": "windows-pilot"}})
                exposed_cua = {t["name"] for t in json.loads(tools_resp.json()["result"]["content"][0]["text"])["tools"]}
                self.assertIn("get_desktop_state", exposed_cua)
                self.assertNotIn("install_extension", exposed_cua)
                self.assertNotIn("run_script", exposed_cua)

                # 6) device_gui_screenshot returns native MCP ImageContent + TextContent
                shot = await self._rpc(client, "tools/call", {"name": "device_gui_screenshot", "arguments": {"device_name": "windows-pilot", "max_image_dimension": 1280}})
                shot_result = shot.json()["result"]
                self.assertFalse(shot_result["isError"])
                img_blocks = [b for b in shot_result["content"] if b["type"] == "image"]
                self.assertEqual(len(img_blocks), 1)
                self.assertEqual(img_blocks[0]["mimeType"], "image/png")
                self.assertEqual(img_blocks[0]["data"], TINY_PNG_B64)

                # 7) Policy guard blocks dangerous tools BEFORE hitting upstream
                calls_before = len(self.daemon.calls)
                blocked_resp = await self._rpc(client, "tools/call", {"name": "device_gui_call", "arguments": {"device_name": "windows-pilot", "tool_name": "install_extension", "arguments": {}}})
                self.assertTrue(blocked_resp.json()["result"]["isError"])
                self.assertIn("tool_blocked_by_policy", blocked_resp.json()["result"]["content"][0]["text"])
                self.assertEqual(len(self.daemon.calls), calls_before)

                # 8) Session recovery on HTTP 404 unknown Mcp-Session-Id
                self.daemon.fail_next_with_404 = True
                click_resp = await self._rpc(client, "tools/call", {"name": "device_gui_call", "arguments": {"device_name": "windows-pilot", "tool_name": "click", "arguments": {"x": 120, "y": 240}}})
                click_result = click_resp.json()["result"]
                self.assertFalse(click_result["isError"])
                self.assertEqual(click_result["content"][0]["text"], "Clicked (120, 240)")
                self.assertEqual(click_result["content"][1]["type"], "image")

                # 9) device_gui_session status & reset
                st = await self._rpc(client, "tools/call", {"name": "device_gui_session", "arguments": {"device_name": "windows-pilot", "action": "status"}})
                st_data = json.loads(st.json()["result"]["content"][0]["text"])
                self.assertTrue(st_data["ok"])
                self.assertEqual(st_data["health_report"], ["status: healthy"])

                rst = await self._rpc(client, "tools/call", {"name": "device_gui_session", "arguments": {"device_name": "windows-pilot", "action": "reset"}})
                self.assertTrue(json.loads(rst.json()["result"]["content"][0]["text"])["previous_session_closed"])


CACHED_LINUX_CUA = Path("/var/lib/device-bridge-controller/package-cache/cua-driver-0.71.1-linux-x64-dd0bb3b33c58.tar.gz")


@unittest.skipIf(unified_mcp is None or not CACHED_LINUX_CUA.is_file(), "Requires cached Linux cua-driver 0.71.1 binary")
class RealCuaDriverBinaryUnifiedE2ETests(unittest.IsolatedAsyncioTestCase):
    """End-to-end test against the real pinned MIT cua-driver 0.71.1 binary through unified device_mcp_server."""

    async def test_real_cua_driver_http_handshake_and_policy_filtering(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            with tarfile.open(CACHED_LINUX_CUA, "r:gz") as tf:
                tf.extract("cua-driver", td_path, filter="data")
            bin_path = td_path / "cua-driver"
            os.chmod(bin_path, 0o755)

            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            token = secrets.token_hex(32)
            env = {
                **os.environ,
                "CUA_DRIVER_RS_MCP_HTTP_PORT": str(port),
                "CUA_DRIVER_RS_MCP_HTTP_TOKEN": token,
                "CUA_DRIVER_RS_TELEMETRY_ENABLED": "0",
                "CUA_TELEMETRY_ENABLED": "0",
                "CUA_TELEMETRY": "0",
                "CUA_DRIVER_PERMISSION_MODE": "standard",
                "CUA_DRIVER_DISABLE_UNRESTRICTED": "1",
            }
            proc = subprocess.Popen(
                [str(bin_path), "serve", "--socket", f"{td}/cua.sock", "--pid-file", f"{td}/cua.pid", "--no-overlay"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                for _ in range(50):
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.1)

                cat_path = td_path / "catalog.json"
                cat_path.write_text(json.dumps({
                    "schema_version": 1,
                    "generated_at": "2026-12-02T00:00:00+00:00",
                    "devices": [{
                        "device_name": "linux-real-e2e",
                        "platform": "linux",
                        "credential_alias": "device-linux-real-e2e-linux",
                        "command_shell": "bash",
                        "admin_access": True,
                    }],
                }))
                reg_path = td_path / "gui-registry.json"
                reg_path.write_text(json.dumps({
                    "schema_version": 1,
                    "generated_at": "2026-12-02T00:00:00+00:00",
                    "devices": [{
                        "device_name": "linux-real-e2e",
                        "platform": "linux",
                        "gui_port": port,
                        "local_port": port,
                        "token": token,
                        "permission_mode": "standard",
                        "cua_version": "0.71.1",
                        "blocked_tools": ["check_for_update", "install_extension", "install_ffmpeg", "run_script", "set_config"],
                    }],
                }))
                reg_path.chmod(0o600)
                cfg = unified_mcp.Config.from_mapping(unified_config_values(cat_path, reg_path))
                oauth_payload = {
                    "active": True,
                    "iss": cfg.issuer,
                    "aud": [cfg.public_url],
                    "scope": "devices",
                    "sub": "owner",
                    "client_id": "e2e",
                    "exp": int(time.time()) + 3600,
                }
                async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=oauth_payload))) as ic:
                    verifier = unified_mcp.IntrospectionVerifier(cfg, client=ic)
                    app = unified_mcp.create_app(cfg, verifier=verifier)
                    async with app.router.lifespan_context(app):
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app),
                            base_url="https://devices.example.test",
                        ) as client:
                            headers = {
                                "Authorization": "Bearer e2e-token",
                                "Content-Type": "application/json",
                                "Accept": "application/json, text/event-stream",
                            }
                            resp = await client.post(
                                "/mcp",
                                headers=headers,
                                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "device_gui_tools", "arguments": {"device_name": "linux-real-e2e"}}},
                            )
                            self.assertEqual(resp.status_code, 200)
                            payload = json.loads(resp.json()["result"]["content"][0]["text"])
                            self.assertTrue(payload["ok"])
                            names = {t["name"] for t in payload["tools"]}
                            self.assertGreaterEqual(len(names), 50)
                            self.assertIn("get_desktop_state", names)
                            self.assertNotIn("install_extension", names)
                            self.assertNotIn("run_script", names)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
