"""Private GUI device registry shared between the controller and Device-Bridge GUI MCP.

Mirrors device_catalog.py's fd-walked, nonsymlink, atomic publication contract,
while enforcing private (non-world-readable) permissions because each enabled
device entry carries its per-device loopback HTTP MCP bearer token (never SSH keys).
"""
from __future__ import annotations

import datetime as dt
import grp
import json
import os
from pathlib import Path
import re
import secrets
import stat

MAX_REGISTRY_BYTES = 512 * 1024
MAX_CONFIG_BYTES = 4096
NAME_RE = re.compile(r"[a-z][a-z0-9-]{1,31}\Z")
TOOL_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,127}\Z")
PLATFORMS = frozenset({"windows", "linux"})
PERMISSION_MODES = frozenset({"standard", "bounded", "unrestricted"})
DEFAULT_BLOCKED_TOOLS = (
    "install_extension",
    "install_ffmpeg",
    "check_for_update",
    "set_config",
    "run_script",
)
DEVICE_FIELDS = frozenset({
    "device_name",
    "platform",
    "gui_port",
    "local_port",
    "token",
    "permission_mode",
    "cua_version",
    "blocked_tools",
})


class GuiRegistryError(ValueError):
    """A sanitized failure code safe to return through the GUI MCP service."""


def valid_gui_token(value: object) -> bool:
    return (
        isinstance(value, str)
        and 32 <= len(value) <= 4096
        and not any(ord(c) <= 32 or ord(c) >= 127 for c in value)
    )


def _normalize_blocked_tools(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not TOOL_NAME_RE.fullmatch(item):
            return None
        if item not in seen:
            seen.add(item)
            out.append(item)
    return sorted(out)


def _device_entry(
    name: object,
    platform: object,
    gui_port: object,
    local_port: object,
    token: object,
    permission_mode: object,
    cua_version: object,
    blocked_tools: object,
) -> dict | None:
    if (
        not isinstance(name, str) or not NAME_RE.fullmatch(name)
        or not isinstance(platform, str) or platform not in PLATFORMS
        or type(gui_port) is not int or not 1024 <= gui_port <= 65535
        or type(local_port) is not int or not 1024 <= local_port <= 65535
        or not valid_gui_token(token)
        or not isinstance(permission_mode, str) or permission_mode not in PERMISSION_MODES
        or not isinstance(cua_version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", cua_version)
    ):
        return None
    normalized_blocked = _normalize_blocked_tools(blocked_tools)
    if normalized_blocked is None:
        return None
    return {
        "device_name": name,
        "platform": platform,
        "gui_port": gui_port,
        "local_port": local_port,
        "token": token,
        "permission_mode": permission_mode,
        "cua_version": cua_version,
        "blocked_tools": normalized_blocked,
    }


def _read_private_token(state: Path, name: str) -> str | None:
    token_path = Path(state) / "devices" / name / "gui-token"
    parent = None
    try:
        parent, filename = _open_parent(token_path)
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
                return None
            raw = stream.read(4097)
        if len(raw) > 4096:
            return None
        token = raw.decode("utf-8").strip()
        return token if valid_gui_token(token) else None
    except (OSError, UnicodeDecodeError, GuiRegistryError):
        return None
    finally:
        if parent is not None:
            os.close(parent)


def build_gui_registry(state: Path, records) -> dict:
    """Project valid, enabled, GUI-enabled devices with their per-device loopback bearer tokens."""
    devices: list[dict] = []
    seen: set[str] = set()
    seen_ports: set[int] = set()
    for record in records:
        if not isinstance(record, dict) or record.get("enabled") is not True:
            continue
        gui = record.get("gui")
        if not isinstance(gui, dict) or gui.get("enabled") is not True:
            continue
        name = record.get("name")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            continue
        token = _read_private_token(state, name)
        if not token:
            continue
        entry = _device_entry(
            name=name,
            platform=record.get("platform", "windows"),
            gui_port=gui.get("gui_port"),
            local_port=gui.get("local_port", 22123),
            token=token,
            permission_mode=gui.get("permission_mode", "standard"),
            cua_version=gui.get("cua_version", "0.71.1"),
            blocked_tools=gui.get("blocked_tools", list(DEFAULT_BLOCKED_TOOLS)),
        )
        if entry is None:
            continue
        if entry["device_name"] in seen or entry["gui_port"] in seen_ports:
            raise GuiRegistryError("gui_registry_invalid")
        seen.add(entry["device_name"])
        seen_ports.add(entry["gui_port"])
        devices.append(entry)
    return {
        "schema_version": 1,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "devices": sorted(devices, key=lambda item: item["device_name"]),
    }


def _validate_registry(value: object) -> dict:
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "generated_at", "devices"}
        or type(value["schema_version"]) is not int or value["schema_version"] != 1
        or not isinstance(value["generated_at"], str)
        or not isinstance(value["devices"], list)
    ):
        raise GuiRegistryError("gui_registry_invalid")
    try:
        stamp = dt.datetime.fromisoformat(value["generated_at"].replace("Z", "+00:00"))
        if stamp.utcoffset() != dt.timedelta(0):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise GuiRegistryError("gui_registry_invalid") from None
    seen: set[str] = set()
    seen_ports: set[int] = set()
    for row in value["devices"]:
        if not isinstance(row, dict) or set(row) != DEVICE_FIELDS:
            raise GuiRegistryError("gui_registry_invalid")
        expected = _device_entry(
            row["device_name"],
            row["platform"],
            row["gui_port"],
            row["local_port"],
            row["token"],
            row["permission_mode"],
            row["cua_version"],
            row["blocked_tools"],
        )
        if expected is None or row != expected or row["device_name"] in seen or row["gui_port"] in seen_ports:
            raise GuiRegistryError("gui_registry_invalid")
        seen.add(row["device_name"])
        seen_ports.add(row["gui_port"])
    return value


def _open_parent(path: Path) -> tuple[int, str]:
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or path.name in ("", ".", ".."):
        raise GuiRegistryError("gui_registry_unavailable")
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor, path.name
    except BaseException:
        os.close(descriptor)
        raise


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise GuiRegistryError("gui_registry_invalid")
        result[key] = value
    return result


def _read_json(path: Path, maximum: int, *, require_private: bool = False):
    parent = None
    try:
        parent, name = _open_parent(path)
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise GuiRegistryError("gui_registry_unavailable")
            if require_private and (stat.S_IMODE(info.st_mode) & 0o027):
                raise GuiRegistryError("gui_registry_unsafe_permissions")
            if info.st_size > maximum:
                raise GuiRegistryError("gui_registry_too_large")
            raw = stream.read(maximum + 1)
        if len(raw) > maximum:
            raise GuiRegistryError("gui_registry_too_large")
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except GuiRegistryError:
        raise
    except (UnicodeError, ValueError, RecursionError):
        raise GuiRegistryError("gui_registry_invalid") from None
    finally:
        if parent is not None:
            os.close(parent)


def read_gui_registry(path: Path) -> dict:
    """Read only a bounded, strictly validated, nonsymlink, non-world-readable GUI registry."""
    try:
        return _validate_registry(_read_json(Path(path), MAX_REGISTRY_BYTES, require_private=True))
    except OSError:
        raise GuiRegistryError("gui_registry_unavailable") from None


def _read_export_config(state: Path, filename: str) -> tuple[Path, str | None] | None:
    try:
        value = _read_json(Path(state) / filename, MAX_CONFIG_BYTES)
    except FileNotFoundError:
        return None
    except OSError:
        raise GuiRegistryError("gui_registry_unavailable") from None
    if not isinstance(value, dict) or not ({"output"} <= set(value) <= {"output", "group"}):
        raise GuiRegistryError("gui_registry_invalid")
    if not isinstance(value["output"], str):
        raise GuiRegistryError("gui_registry_invalid")
    group = value.get("group")
    if group is not None and (not isinstance(group, str) or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", group)):
        raise GuiRegistryError("gui_registry_invalid")
    output = Path(value["output"])
    if not output.is_absolute() or ".." in output.parts or output.name not in {"registry.json", "gui-registry.json"}:
        raise GuiRegistryError("gui_registry_invalid")
    if output == state or state in output.parents:
        raise GuiRegistryError("gui_registry_invalid")
    return output, group


def _write_atomic(path: Path, raw: bytes, mode: int, *, group: str | None = None) -> None:
    parent = None
    temporary = None
    try:
        parent, name = _open_parent(path)
        try:
            existing = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise GuiRegistryError("gui_registry_unavailable")
        gid = -1
        if group is not None and os.geteuid() == 0:
            try:
                gid = grp.getgrnam(group).gr_gid
            except KeyError:
                raise GuiRegistryError("gui_registry_group_missing") from None
        temporary = ".device-gui-registry-" + secrets.token_hex(12) + ".tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=parent)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            if gid >= 0:
                os.fchown(stream.fileno(), -1, gid)
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        temporary = None
        os.fsync(parent)
    except GuiRegistryError:
        raise
    except OSError:
        raise GuiRegistryError("gui_registry_unavailable") from None
    finally:
        if parent is not None:
            try:
                if temporary is not None:
                    os.unlink(temporary, dir_fd=parent)
            finally:
                os.close(parent)


def invalidate_gui_registry(path: Path) -> bool:
    parent = None
    try:
        parent, name = _open_parent(path)
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            return False
        os.unlink(name, dir_fd=parent)
        os.fsync(parent)
        return True
    except FileNotFoundError:
        return True
    except (OSError, GuiRegistryError):
        return False
    finally:
        if parent is not None:
            os.close(parent)


def write_gui_registry(path: Path, registry: dict, *, group: str | None = None) -> None:
    raw = (json.dumps(_validate_registry(registry), ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if len(raw) > MAX_REGISTRY_BYTES:
        raise GuiRegistryError("gui_registry_too_large")
    _write_atomic(path, raw, 0o640 if group else 0o600, group=group)


def publish_gui_registry(state: Path, records) -> dict:
    """Controller-only atomic export of private GUI device tokens/ports."""
    previous_cfg = output_cfg = None
    try:
        try:
            previous_cfg = _read_export_config(state, "gui-export-destination.json")
        finally:
            output_cfg = _read_export_config(state, "gui-export.json")
        prev_path = previous_cfg[0] if previous_cfg else None
        out_path = output_cfg[0] if output_cfg else None
        out_group = output_cfg[1] if output_cfg else None
        if prev_path is not None and prev_path != out_path and not invalidate_gui_registry(prev_path):
            raise GuiRegistryError("gui_registry_unavailable")
        if out_path is None:
            return {"ok": True, "gui_registry_enabled": False}
        receipt_obj = {"output": str(out_path)}
        if out_group:
            receipt_obj["group"] = out_group
        _write_atomic(state / "gui-export-destination.json", (json.dumps(receipt_obj) + "\n").encode(), 0o600)
        registry = build_gui_registry(state, records())
        write_gui_registry(out_path, registry, group=out_group)
        return {
            "ok": True,
            "gui_registry_enabled": True,
            "device_count": len(registry["devices"]),
            "generated_at": registry["generated_at"],
        }
    except Exception:
        targets = {
            cfg[0] for cfg in (previous_cfg, output_cfg)
            if cfg is not None and cfg[0] is not None
        }
        try:
            results = [invalidate_gui_registry(path) for path in targets]
            withdrawn = bool(results) and all(results)
        except Exception:
            withdrawn = False
        raise GuiRegistryError(
            "gui_registry_export_failed_withdrawn" if withdrawn else "gui_registry_export_failed"
        ) from None
