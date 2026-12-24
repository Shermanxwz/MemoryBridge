"""Integrated Device-Bridge & multimodal GUI MCP tools for MemoryBridge."""
from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from .device_catalog import NAME_RE, CatalogError, read_catalog
from .device_gui_client import CuaDevicePool, register_gui_tools
from .device_gui_registry import GuiRegistryError, read_gui_registry


def register_device_bridge_tools(
    server: MCPServer,
    *,
    authorized: Callable[[], bool],
    catalog_path: Path | None = None,
    gui_registry_path: Path | None = None,
) -> CuaDevicePool | None:
    cat_env = os.environ.get("MEMORYBRIDGE_DEVICE_CATALOG_PATH", "").strip()
    gui_env = os.environ.get("MEMORYBRIDGE_DEVICE_GUI_REGISTRY_PATH", "").strip()
    cat_path = catalog_path or (Path(cat_env) if cat_env else None)
    gui_path = gui_registry_path or (Path(gui_env) if gui_env else None)
    if cat_path is None or not cat_path.exists():
        return None

    gui_enabled_mode = gui_path is not None and gui_path.exists()
    pool = CuaDevicePool() if gui_enabled_mode else None

    def catalog():
        try:
            return read_catalog(cat_path), None
        except CatalogError:
            return None, {
                "ok": False,
                "error": "device_catalog_unavailable",
                "message": "Device catalog is unavailable; the controller must refresh its export.",
            }

    def gui_index() -> dict[str, dict]:
        if gui_path is None or not gui_path.exists():
            return {}
        try:
            reg = read_gui_registry(gui_path)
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

    annotations = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )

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
        matched = [
            row
            for row in value["devices"]
            if (not platform or row["platform"] == platform)
            and (
                not query
                or query in row["device_name"].casefold()
                or query in row["credential_alias"].casefold()
            )
        ]
        if gui_enabled_mode:
            gmap = gui_index()
            rows = [
                {**row, **(gmap.get(row["device_name"]) or {"gui_enabled": False})}
                for row in matched
            ]
        else:
            rows = matched
        return {
            "ok": True,
            "provider": "Device-Bridge",
            "devices": rows,
            "generated_at": value["generated_at"],
            "connection_state": "not_checked",
            "usage": (
                "Select an exact device_name: use device_bridge_usage + MemoryBridge credential_use for CLI, "
                "or device_gui_list / device_gui_screenshot / device_gui_state / device_gui_call for GUI."
                if gui_enabled_mode
                else "Select an exact device_name, call device_bridge_usage, then use its alias with MemoryBridge credential_use."
            ),
        }

    @server.tool(title="Get a device's MemoryBridge call guide", annotations=annotations)
    async def device_bridge_usage(device_name: str) -> dict:
        """Get the exact MemoryBridge credential_use alias, shell guide, and GUI availability for one device."""
        if not authorized():
            return {"ok": False, "error": "device_access_denied"}
        if not NAME_RE.fullmatch(device_name):
            return {"ok": False, "error": "invalid_device_name"}
        value, error = catalog()
        if error:
            return error
        device = next(
            (row for row in value["devices"] if row["device_name"] == device_name),
            None,
        )
        if device is None:
            return {"ok": False, "error": "unknown_device"}
        shell_guide = (
            "The default SSH shell is cmd.exe. For PowerShell commands explicitly invoke "
            "powershell.exe -NoProfile -NonInteractive -Command with correctly quoted arguments."
            if device["platform"] == "windows"
            else "Commands run through the device's bash shell."
        )
        response: dict = {
            "ok": True,
            "provider": "Device-Bridge",
            "device": device,
            "connection_state": "not_checked",
            "shell_guide": shell_guide,
            "memorybridge_call_example": {
                "tool": "credential_use",
                "arguments": {
                    "alias": device["credential_alias"],
                    "connector": "ssh_exec",
                    "parameters": {"command": "hostname"},
                },
            },
            "usage": (
                "This is an example, not an executed command. Use this exact alias for the "
                "user-authorized operation."
            ),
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
            registry_path=gui_path,
            authorized=authorized,
            pool=pool,
        )

    return pool
