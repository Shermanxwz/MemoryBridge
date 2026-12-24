"""Authenticated wire checks for the optional, discovery-only MCP service."""
from __future__ import annotations

import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

try:
    import httpx
    from mcp.server.auth.provider import AccessToken

except ImportError:
    discovery = None
else:
    import device_mcp_server as discovery


def config_values(path):
    return {"public_url": "https://devices.example.test/device-bridge/mcp",
            "issuer": "https://login.example.test/realm",
            "introspection_endpoint": "https://login.example.test/realm/introspect",
            "introspection_client_id": "device-resource",
            "introspection_client_secret": "test-introspection",
            "allowed_subjects": ["owner"], "catalog_path": str(path)}


def rows():
    return [{"device_name": "linux-workstation", "platform": "linux",
             "credential_alias": "device-linux-workstation-linux", "command_shell": "bash", "admin_access": True},
            {"device_name": "windows-x", "platform": "windows",
             "credential_alias": "device-windows-x-windows", "command_shell": "cmd.exe", "admin_access": True}]


@unittest.skipIf(discovery is None, "Install requirements-mcp.txt to test the optional MCP")
class ConfigurationTests(unittest.TestCase):
    def test_valid_configuration_is_loopback_and_secret_safe(self):
        cfg = discovery.Config.from_mapping(config_values(Path("/test/catalog.json")))
        self.assertEqual((cfg.host, cfg.port), ("127.0.0.1", 18767))
        self.assertNotIn("test-introspection", repr(cfg))

    def test_config_rejects_missing_auth_or_public_listener(self):
        base = config_values(Path("/test/catalog.json"))
        bad = [{"allowed_subjects": []}, {"allowed_subjects": "owner"},
               {"introspection_client_secret": ""}, {"public_url": "http://devices.example.test/mcp"},
               {"issuer": "https://user@login.example.test"}, {"host": "0.0.0.0"},
               {"port": True}, {"port": 443}, {"catalog_path": "relative.json"},
               {"introspection_endpoint": "http://public.example.test/introspect"},
               {"unexpected_bypass": True}]
        for changes in bad:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                discovery.Config.from_mapping({**base, **changes})

    def test_internal_loopback_introspection_is_allowed(self):
        base = config_values(Path("/test/catalog.json"))
        for url in ("http://127.0.0.1:18080/token", "http://[::1]:18080/token"):
            cfg = discovery.Config.from_mapping({**base, "introspection_endpoint": url})
            self.assertEqual(cfg.introspection_endpoint, url)

    def test_secret_config_rejects_public_permissions_and_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.json"
            path.write_text(json.dumps(config_values(Path(directory) / "catalog.json")))
            path.chmod(0o640)
            self.assertEqual(discovery.load_config(path).allowed_subjects, ("owner",))
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "configuration_unavailable_or_unsafe"):
                discovery.load_config(path)
            path.chmod(0o600)
            link = Path(directory) / "link.json"
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                discovery.load_config(link)


@unittest.skipIf(discovery is None, "Install requirements-mcp.txt to test the optional MCP")
class DeviceMCPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.catalog_path = Path(self.temporary.name) / "catalog.json"
        self.catalog = {"schema_version": 1, "generated_at": "2026-10-30T12:00:00+00:00", "devices": rows()}
        self.catalog_path.write_text(json.dumps(self.catalog))
        self.config = discovery.Config.from_mapping(config_values(self.catalog_path))
        self.payload = {"active": True, "iss": self.config.issuer, "aud": [self.config.public_url],
                        "scope": "devices offline_access", "sub": "owner", "client_id": "test-client",
                        "exp": int(time.time()) + 3600}
        self.requests = []

        async def handler(request):
            self.requests.append(request)
            token = parse_qs(request.content.decode()).get("token", [""])[0]
            if token != "accepted-token":
                return httpx.Response(200, json={"active": False})
            return httpx.Response(200, json=self.payload)

        self.introspection_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.verifier = discovery.IntrospectionVerifier(self.config, client=self.introspection_client)

    async def asyncTearDown(self):
        await self.introspection_client.aclose()
        self.temporary.cleanup()

    def token(self, **changes):
        fields = {"token": "accepted-token", "client_id": "test-client", "subject": "owner",
                  "scopes": ["devices"], "expires_at": int(time.time()) + 3600,
                  "resource": self.config.public_url, "claims": {"iss": self.config.issuer}}
        return AccessToken(**{**fields, **changes})

    async def call(self, name, args=None, token=None):
        server = discovery.build_server(self.config, verifier=self.verifier)
        with patch.object(discovery, "get_access_token", return_value=token or self.token()):
            result = await server.call_tool(name, args or {})
        return json.loads(result.content[0].text)

    async def wire(self, requests):
        app = discovery.create_app(self.config, verifier=self.verifier)
        output = []
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="https://devices.example.test") as client:
                for method, path, body, token in requests:
                    headers = {"Accept": "application/json, text/event-stream"}
                    if token is not None:
                        headers["Authorization"] = "Bearer " + token
                    output.append(await client.request(method, path, json=body, headers=headers))
        return output

    @staticmethod
    def rpc(method, **params):
        return {"jsonrpc": "2.0", "id": 1, "method": method, "params": {
            **params, "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                                 "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
                                 "io.modelcontextprotocol/clientCapabilities": {}}}}

    async def test_verifier_checks_binding_owner_and_all_auth_claims(self):
        accepted = await self.verifier.verify_token("accepted-token")
        self.assertEqual(accepted.subject, "owner")
        self.assertEqual(accepted.resource, self.config.public_url)
        self.assertTrue(self.requests[0].headers["authorization"].startswith("Basic "))
        self.assertEqual(str(self.requests[0].url), self.config.introspection_endpoint)
        original = copy.deepcopy(self.payload)
        changes = [{"active": False}, {"active": "true"}, {"iss": self.config.issuer + "/"},
                   {"iss": None}, {"aud": ["https://memory.example.test/mcp"]}, {"aud": None},
                   {"resource": "https://other.example.test/mcp"}, {"scope": "memory"},
                   {"scope": None}, {"sub": "someone-else"}, {"sub": None},
                   {"exp": int(time.time()) - 1}, {"exp": None}, {"exp": True}, {"exp": "9999999999"},
                   {"exp": 10**400}]
        for delta in changes:
            with self.subTest(delta=delta):
                self.payload = {**original, **delta}
                self.assertIsNone(await self.verifier.verify_token("accepted-token"))

    async def test_introspection_failures_are_fail_closed(self):
        for response in [httpx.Response(500), httpx.Response(200, content=b"not-json"),
                         httpx.Response(302, headers={"Location": "https://other.example.test/steal"}),
                         httpx.Response(200, json=["active"])]:
            with self.subTest(status=response.status_code):
                async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: response)) as client:
                    self.assertIsNone(await discovery.IntrospectionVerifier(self.config, client=client)
                                      .verify_token("accepted-token"))

    async def test_list_is_filtered_current_metadata_and_not_connection_claim(self):
        before = self.catalog_path.read_bytes()
        result = await self.call("device_bridge_list", {"query": "WORKSTATION"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "Device-Bridge")
        self.assertEqual(result["devices"], [rows()[0]])
        self.assertEqual(result["connection_state"], "not_checked")
        windows = await self.call("device_bridge_list", {"platform": "windows"})
        self.assertEqual(windows["devices"], [rows()[1]])
        alias = await self.call("device_bridge_list", {"query": "device-windows-x-windows"})
        self.assertEqual(alias["devices"], [rows()[1]])
        missing = await self.call("device_bridge_list", {"query": "not-enrolled"})
        self.assertEqual(missing["devices"], [])
        self.assertEqual(self.requests, [])  # Direct tool calls never contact devices or MemoryBridge.
        self.assertEqual(self.catalog_path.read_bytes(), before)

    async def test_usage_returns_exact_alias_and_explicit_windows_shell(self):
        for row in rows():
            result = await self.call("device_bridge_usage", {"device_name": row["device_name"]})
            self.assertEqual(result["device"], row)
            self.assertEqual(result["memorybridge_call_example"], {"tool": "credential_use", "arguments": {
                "alias": row["credential_alias"], "connector": "ssh_exec", "parameters": {"command": "hostname"}}})
            self.assertEqual(result["connection_state"], "not_checked")
            self.assertIn("cmd.exe" if row["platform"] == "windows" else "bash", result["shell_guide"])
        missing = await self.call("device_bridge_usage", {"device_name": "unknown-device"})
        self.assertEqual(missing["error"], "unknown_device")

    async def test_tools_recheck_auth_and_do_not_read_catalog_when_denied(self):
        server = discovery.build_server(self.config, verifier=self.verifier)
        invalid = [None, self.token(subject="someone-else"), self.token(scopes=["memory"]),
                   self.token(resource="https://memory.example.test/mcp"),
                   self.token(expires_at=int(time.time()) - 5), self.token(claims={})]
        for token in invalid:
            with self.subTest(token=token), patch.object(discovery, "get_access_token", return_value=token), \
                    patch.object(discovery, "read_catalog", side_effect=AssertionError("must not read")):
                for name, args in [("device_bridge_list", {}),
                                   ("device_bridge_usage", {"device_name": "windows-x"})]:
                    result = await server.call_tool(name, args)
                    self.assertEqual(json.loads(result.content[0].text)["error"], "device_access_denied")

    async def test_invalid_filters_and_unknown_device_are_not_guessed(self):
        for name, args, error in [("device_bridge_list", {"platform": "macos"}, "invalid_platform"),
                                  ("device_bridge_list", {"query": "x" * 101}, "invalid_query"),
                                  ("device_bridge_list", {"query": "x\n"}, "invalid_query"),
                                  ("device_bridge_usage", {"device_name": "../windows-x"}, "invalid_device_name")]:
            with self.subTest(args=args):
                self.assertEqual((await self.call(name, args))["error"], error)

    async def test_broken_catalog_returns_safe_error_without_leaking_content(self):
        self.catalog_path.write_text('{"private_key":"DO_NOT_PRINT"')
        for name, args in [("device_bridge_list", {}),
                           ("device_bridge_usage", {"device_name": "windows-x"})]:
            result = await self.call(name, args)
            self.assertEqual(result["error"], "device_catalog_unavailable")
            self.assertNotIn("DO_NOT_PRINT", json.dumps(result))
        self.catalog_path.unlink()
        self.assertEqual((await self.call("device_bridge_list"))["error"], "device_catalog_unavailable")

    async def test_wire_requires_auth_and_exposes_resource_specific_metadata(self):
        outputs = await self.wire([
            ("POST", "/mcp", self.rpc("tools/list"), None),
            ("POST", "/mcp", self.rpc("tools/list"), "wrong-token"),
            ("GET", "/.well-known/oauth-protected-resource/device-bridge/mcp", None, None),
        ])
        self.assertEqual([r.status_code for r in outputs], [401, 401, 200])
        self.assertIn("/.well-known/oauth-protected-resource/device-bridge/mcp",
                      outputs[0].headers["www-authenticate"])
        self.assertEqual(outputs[2].json()["resource"], self.config.public_url)
        self.assertEqual(outputs[2].json()["authorization_servers"], [self.config.issuer])
        self.assertEqual(outputs[2].json()["scopes_supported"], ["devices"])
        self.assertEqual(len(self.requests), 1)

    async def test_authenticated_wire_discovery_and_call_have_exact_readonly_surface(self):
        outputs = await self.wire([
            ("POST", "/mcp", self.rpc("tools/list"), "accepted-token"),
            ("POST", "/mcp", self.rpc("tools/call", name="device_bridge_list", arguments={"platform": "windows"}),
             "accepted-token"),
            ("POST", "/mcp", self.rpc("tools/call", name="device_bridge_usage", arguments={"device_name": "windows-x"}),
             "accepted-token"),
        ])
        self.assertEqual([r.status_code for r in outputs], [200, 200, 200])
        tool_rows = outputs[0].json()["result"]["tools"]
        self.assertEqual({row["name"] for row in tool_rows}, {"device_bridge_list", "device_bridge_usage"})
        for tool in tool_rows:
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertTrue(tool["annotations"]["idempotentHint"])
            self.assertFalse(tool["annotations"]["destructiveHint"])
            self.assertFalse(tool["annotations"]["openWorldHint"])
        listed = json.loads(outputs[1].json()["result"]["content"][0]["text"])
        self.assertEqual(listed["devices"], [rows()[1]])
        used = json.loads(outputs[2].json()["result"]["content"][0]["text"])
        self.assertEqual(used["device"]["credential_alias"], "device-windows-x-windows")
        self.assertEqual(len(self.requests), 3)

    async def test_wire_rejects_wrong_scope_audience_owner_and_expiry(self):
        original = copy.deepcopy(self.payload)
        for delta in [{"scope": "memory"}, {"aud": "https://memory.example.test/mcp"},
                      {"sub": "other-owner"}, {"exp": int(time.time()) - 1}]:
            self.payload = {**original, **delta}
            outputs = await self.wire([("POST", "/mcp", self.rpc("tools/list"), "accepted-token")])
            self.assertEqual(outputs[0].status_code, 401)


if __name__ == "__main__":
    unittest.main()
