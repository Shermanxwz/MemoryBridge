"""Authenticated Device-Bridge MCP: device discovery + optional native multimodal GUI (cua-driver).

SSH command execution stays strictly in MemoryBridge; SSH keys and controller
state remain inaccessible to this service. When `gui_registry_path` is configured,
this server additionally exposes 6 device-scoped multimodal GUI tools backed by
pinned MIT cua-driver loopback HTTP MCP daemons.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import stat
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl

from device_catalog import CatalogError, read_catalog
from device_gui_client import CuaDevicePool, register_gui_tools
from device_gui_registry import GuiRegistryError, read_gui_registry

SCOPE = "devices"
NAME_RE = re.compile(r"[a-z][a-z0-9-]{1,31}\Z")
INSTRUCTIONS = (
    "Device-Bridge discovers the owner's enrolled Windows and Linux computers. "
    "For a device task, call device_bridge_list with its name when known, then "
    "device_bridge_usage for the exact selected device. Results provide the existing "
    "MemoryBridge credential alias and a credential_use call example. Perform only "
    "the user-authorized operation through MemoryBridge credential_use. Call its "
    "credential_list only if the alias needs reconciliation; never request or copy keys. "
    "This server does not execute commands. A registered device is not proof it is "
    "online; choose among ambiguous matches before acting and report actual execution results."
)
UNIFIED_INSTRUCTIONS = (
    "Device-Bridge discovers and controls the owner's enrolled Windows and Linux computers. "
    "Start with device_bridge_list to find exact device names, MemoryBridge SSH aliases, "
    "and whether native GUI (cua-driver) is enabled on each device. "
    "For shell/CLI tasks, call device_bridge_usage for the selected device and run the "
    "user-authorized command through MemoryBridge credential_use (ssh_exec); this server "
    "never holds SSH keys or runs arbitrary shell scripts. "
    "For desktop vision and GUI control, call device_gui_list to verify live online status, "
    "device_gui_screenshot for native MCP image captures, device_gui_state for window lists "
    "and accessibility trees, device_gui_tools to inspect allowlisted cua-driver tool schemas, "
    "and device_gui_call to perform user-authorized UI actions."
)


def _url(value: object, *, loopback_http: bool = False) -> str:
    if not isinstance(value, str) or not value or any(ord(c) < 33 for c in value):
        raise ValueError("invalid_configuration_url")
    try:
        parsed = urlsplit(value)
        valid_scheme = parsed.scheme == "https" or (
            loopback_http and parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
        )
        if (not valid_scheme or not parsed.hostname or parsed.username or parsed.password
                or parsed.fragment or parsed.query or parsed.port == 0):
            raise ValueError
    except ValueError:
        raise ValueError("invalid_configuration_url") from None
    return value


@dataclass(frozen=True)
class Config:
    public_url: str
    issuer: str
    introspection_endpoint: str
    introspection_client_id: str
    introspection_client_secret: str = field(repr=False)
    allowed_subjects: tuple[str, ...]
    catalog_path: Path
    host: str = "127.0.0.1"
    port: int = 18767
    gui_registry_path: Path | None = None

    @classmethod
    def from_mapping(cls, value: object) -> "Config":
        required = {"public_url", "issuer", "introspection_endpoint", "introspection_client_id",
                    "introspection_client_secret", "allowed_subjects", "catalog_path"}
        optional = {"host", "port", "gui_registry_path"}
        if not isinstance(value, dict) or required - value.keys() or value.keys() - required - optional:
            raise ValueError("invalid_configuration_fields")
        subjects = value["allowed_subjects"]
        if (not isinstance(subjects, list) or not subjects
                or any(not isinstance(s, str) or not s.strip() or len(s) > 200
                       or any(ord(c) < 32 for c in s) for s in subjects)):
            raise ValueError("owner_allowlist_required")
        for key in ("introspection_client_id", "introspection_client_secret"):
            if not isinstance(value[key], str) or not value[key].strip():
                raise ValueError("introspection_credentials_required")
        path = value["catalog_path"]
        if not isinstance(path, str) or not Path(path).is_absolute() or "\x00" in path:
            raise ValueError("absolute_catalog_path_required")
        gui_raw = value.get("gui_registry_path")
        gui_path: Path | None = None
        if gui_raw is not None:
            if not isinstance(gui_raw, str) or not Path(gui_raw).is_absolute() or "\x00" in gui_raw:
                raise ValueError("absolute_gui_registry_path_required")
            gui_path = Path(gui_raw)
        host, port = value.get("host", "127.0.0.1"), value.get("port", 18767)
        if host not in {"127.0.0.1", "::1"} or type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("loopback_listener_required")
        return cls(public_url=_url(value["public_url"]), issuer=_url(value["issuer"]),
                   introspection_endpoint=_url(value["introspection_endpoint"], loopback_http=True),
                   introspection_client_id=value["introspection_client_id"],
                   introspection_client_secret=value["introspection_client_secret"],
                   allowed_subjects=tuple(dict.fromkeys(subjects)), catalog_path=Path(path),
                   host=host, port=port, gui_registry_path=gui_path)


def load_config(path: Path) -> Config:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_size > 65536
                    or stat.S_IMODE(info.st_mode) & 0o027):
                raise ValueError
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError
        value = json.loads(raw)
    except (OSError, ValueError, UnicodeDecodeError):
        raise ValueError("configuration_unavailable_or_unsafe") from None
    return Config.from_mapping(value)


class IntrospectionVerifier(TokenVerifier):
    """Accept only active, unexpired owner tokens bound to this resource and scope."""

    def __init__(self, config: Config, *, client: httpx.AsyncClient | None = None):
        self.config = config
        self.client = client or httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False)
        self._owns_client = client is None

    async def verify_token(self, token: str) -> AccessToken | None:
        if not isinstance(token, str) or not token or len(token) > 16384:
            return None
        try:
            response = await self.client.post(
                self.config.introspection_endpoint,
                data={"token": token},
                auth=httpx.BasicAuth(self.config.introspection_client_id, self.config.introspection_client_secret),
                headers={"Accept": "application/json"},
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            return None
        if not isinstance(payload, dict) or payload.get("active") is not True:
            return None
        if payload.get("iss") != self.config.issuer or payload.get("sub") not in self.config.allowed_subjects:
            return None
        binding = payload.get("resource", payload.get("aud"))
        audiences = [binding] if isinstance(binding, str) else binding
        if (not isinstance(audiences, list) or any(not isinstance(a, str) for a in audiences)
                or self.config.public_url not in audiences):
            return None
        raw_scopes = payload.get("scope", payload.get("scopes"))
        scopes = raw_scopes.split() if isinstance(raw_scopes, str) else raw_scopes
        if not isinstance(scopes, list) or any(not isinstance(s, str) for s in scopes) or SCOPE not in scopes:
            return None
        expires = payload.get("exp")
        if (type(expires) not in (int, float) or (isinstance(expires, float) and not math.isfinite(expires))
                or expires <= time.time() or expires > 2**63 - 1):
            return None
        client_id = payload.get("client_id") or payload.get("azp") or payload["sub"]
        if not isinstance(client_id, str) or not client_id:
            return None
        return AccessToken(token=token, client_id=client_id, scopes=scopes, expires_at=int(expires),
                           resource=self.config.public_url, subject=payload["sub"],
                           claims={"iss": self.config.issuer})

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()


def transport_security(config: Config) -> TransportSecuritySettings:
    public = urlsplit(config.public_url)
    host = f"[{config.host}]" if ":" in config.host else config.host
    return TransportSecuritySettings(
        allowed_hosts=sorted({public.netloc, public.hostname, host, f"{host}:{config.port}", "localhost"}),
        allowed_origins=[f"{public.scheme}://{public.netloc}"],
    )


def build_server(
    config: Config,
    *,
    verifier: IntrospectionVerifier | None = None,
    upstream_client_factory=None,
) -> MCPServer:
    verifier = verifier or IntrospectionVerifier(config)
    gui_enabled_mode = config.gui_registry_path is not None
    pool = CuaDevicePool(client_factory=upstream_client_factory) if gui_enabled_mode else None

    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield
        finally:
            if pool is not None:
                await pool.close_all()
            await verifier.close()

    server = MCPServer(
        name="Device-Bridge",
        title="Device-Bridge devices & GUI" if gui_enabled_mode else "Device-Bridge devices",
        version="0.2.0" if gui_enabled_mode else "0.1.0",
        instructions=UNIFIED_INSTRUCTIONS if gui_enabled_mode else INSTRUCTIONS,
        token_verifier=verifier,
        lifespan=lifespan,
        auth=AuthSettings(issuer_url=AnyHttpUrl(config.issuer), resource_server_url=AnyHttpUrl(config.public_url),
                          required_scopes=[SCOPE], validate_token_resource=True),
    )

    def authorized() -> bool:
        token = get_access_token()
        return bool(token is not None and token.subject in config.allowed_subjects and SCOPE in token.scopes
                    and token.resource == config.public_url and token.expires_at is not None
                    and token.expires_at > time.time() and (token.claims or {}).get("iss") == config.issuer)

    def catalog():
        try:
            return read_catalog(config.catalog_path), None
        except CatalogError:
            return None, {"ok": False, "error": "device_catalog_unavailable",
                          "message": "Device catalog is unavailable; the controller must refresh its export."}

    def gui_index() -> dict[str, dict]:
        """Project non-secret GUI enablement metadata by device_name (never exposes tokens/ports)."""
        if config.gui_registry_path is None:
            return {}
        try:
            reg = read_gui_registry(config.gui_registry_path)
        except GuiRegistryError:
            return {}
        return {
            item["device_name"]: {
                "gui_enabled": True,
                "gui_cua_version": item["cua_version"],
                "gui_permission_mode": item["permission_mode"],
            }
            for item in reg["devices"]
        }

    annotations = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                                  idempotent_hint=True, open_world_hint=False)

    @server.tool(title="Find Device-Bridge computers", annotations=annotations)
    async def device_bridge_list(query: str = "", platform: str = "") -> dict:
        """Find enrolled Windows/Linux devices and exact MemoryBridge aliases for a device task.

        Filter by a device name or credential alias. This reads registration metadata only;
        it never contacts computers or proves they are online. Use device_bridge_usage for
        the selected device, then MemoryBridge credential_use for authorized CLI operations
        (or device_gui_* tools when GUI is enabled).
        """
        if not authorized():
            return {"ok": False, "error": "device_access_denied"}
        if len(query) > 100 or any(ord(c) < 32 for c in query):
            return {"ok": False, "error": "invalid_query"}
        platform = platform.strip().casefold()
        if platform not in {"", "windows", "linux"}:
            return {"ok": False, "error": "invalid_platform"}
        value, error = catalog()
        if error:
            return error
        query = query.strip().casefold()
        matched = [row for row in value["devices"]
                   if (not platform or row["platform"] == platform)
                   and (not query or query in row["device_name"].casefold()
                        or query in row["credential_alias"].casefold())]
        if gui_enabled_mode:
            gmap = gui_index()
            rows = [
                {**row, **(gmap.get(row["device_name"]) or {"gui_enabled": False})}
                for row in matched
            ]
        else:
            rows = matched
        return {"ok": True, "provider": "Device-Bridge", "devices": rows,
                "generated_at": value["generated_at"], "connection_state": "not_checked",
                "usage": (
                    "Select an exact device_name: use device_bridge_usage + MemoryBridge credential_use for CLI, "
                    "or device_gui_list / device_gui_screenshot / device_gui_state / device_gui_call for GUI."
                    if gui_enabled_mode else
                    "Select an exact device_name, call device_bridge_usage, then use its alias with "
                    "MemoryBridge credential_use. Only reconcile with credential_list if necessary. "
                    "Multiple matches require choosing the intended device; registration does not prove online access."
                )}

    @server.tool(title="Get a device's MemoryBridge call guide", annotations=annotations)
    async def device_bridge_usage(device_name: str) -> dict:
        """Get the exact MemoryBridge credential_use alias, shell guide, and GUI availability for one device.

        Returns a harmless hostname command example, not its execution result. Replace the
        command only with the operation the user requested. A missing MemoryBridge connection
        needs connection/authorization, never copied keys or a new vault.
        """
        if not authorized():
            return {"ok": False, "error": "device_access_denied"}
        if not NAME_RE.fullmatch(device_name):
            return {"ok": False, "error": "invalid_device_name"}
        value, error = catalog()
        if error:
            return error
        device = next((row for row in value["devices"] if row["device_name"] == device_name), None)
        if device is None:
            return {"ok": False, "error": "unknown_device"}
        shell_guide = (
            "The default SSH shell is cmd.exe. For PowerShell commands explicitly invoke "
            "powershell.exe -NoProfile -NonInteractive -Command with correctly quoted arguments."
            if device["platform"] == "windows" else "Commands run through the device's bash shell."
        )
        response: dict = {
            "ok": True,
            "provider": "Device-Bridge",
            "device": device,
            "connection_state": "not_checked",
            "shell_guide": shell_guide,
            "memorybridge_call_example": {"tool": "credential_use", "arguments": {
                "alias": device["credential_alias"], "connector": "ssh_exec", "parameters": {"command": "hostname"}}},
            "usage": "This is an example, not an executed command. Use this exact alias for the "
                     "user-authorized operation. MemoryBridge checks its own credential permissions; "
                     "if access is denied, report it and do not bypass authorization.",
        }
        if gui_enabled_mode:
            ginfo = gui_index().get(device_name)
            if ginfo:
                response["gui_enabled"] = True
                response["gui_cua_version"] = ginfo["gui_cua_version"]
                response["gui_permission_mode"] = ginfo["gui_permission_mode"]
                response["gui_usage"] = (
                    f"GUI is enabled on {device_name}. Call device_gui_screenshot, device_gui_state, "
                    "device_gui_tools, or device_gui_call directly on this server for multimodal desktop control."
                )
            else:
                response["gui_enabled"] = False
                response["gui_usage"] = (
                    f"GUI is not yet enabled on {device_name} (may be offline pending gui-sync, or opted out)."
                )
        return response

    if gui_enabled_mode and pool is not None:
        register_gui_tools(
            server,
            registry_path=config.gui_registry_path,
            authorized=authorized,
            pool=pool,
        )

    server._device_bridge_verifier = verifier
    server._device_gui_pool = pool
    return server


def create_app(
    config: Config,
    *,
    verifier: IntrospectionVerifier | None = None,
    upstream_client_factory=None,
):
    max_body = 2 * 1024 * 1024 if config.gui_registry_path is not None else 16384
    return build_server(
        config,
        verifier=verifier,
        upstream_client_factory=upstream_client_factory,
    ).streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        max_request_body_size=max_body,
        transport_security=transport_security(config),
        host=config.host,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    try:
        config = load_config(args.config)
    except ValueError as error:
        parser.exit(2, f"Device-Bridge MCP: {error}\n")
    import uvicorn

    uvicorn.run(create_app(config), host=config.host, port=config.port, access_log=False, log_level="info")


if __name__ == "__main__":
    main()
