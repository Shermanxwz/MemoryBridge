"""Key-free device discovery snapshots shared by the controller and optional MCP.

The controller publishes a small projection outside its private state directory.
The MCP reader consumes only this projection; it never opens controller records,
credentials, or keys and has no execution capability.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import secrets
import stat

MAX_CATALOG_BYTES = 256 * 1024
MAX_CONFIG_BYTES = 4096
NAME_RE = re.compile(r"[a-z][a-z0-9-]{1,31}\Z")
SHELLS = {"windows": "cmd.exe", "linux": "bash"}
DEVICE_FIELDS = {"device_name", "platform", "credential_alias", "command_shell", "admin_access"}


class CatalogError(ValueError):
    """A sanitized failure code safe to return through the discovery service."""


def _device(name, platform, alias, admin_access):
    if (not isinstance(name, str) or not NAME_RE.fullmatch(name)
            or not isinstance(platform, str) or platform not in SHELLS
            or alias != f"device-{name}-{platform}" or type(admin_access) is not bool):
        return None
    return {"device_name": name, "platform": platform, "credential_alias": alias,
            "command_shell": SHELLS[platform], "admin_access": admin_access}


def build_catalog(records) -> dict:
    """Project valid, enabled, MemoryBridge-registered records without secrets."""
    devices = []
    seen = set()
    for record in records:
        if not isinstance(record, dict) or record.get("enabled") is not True:
            continue
        device = _device(record.get("name"), record.get("platform"), record.get("vault_alias"),
                         record.get("admin_access"))
        if device is None:
            continue
        if device["device_name"] in seen:
            raise CatalogError("catalog_invalid")
        seen.add(device["device_name"])
        devices.append(device)
    return {"schema_version": 1,
            "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "devices": sorted(devices, key=lambda device: device["device_name"])}


def _validate_catalog(value) -> dict:
    if (not isinstance(value, dict) or set(value) != {"schema_version", "generated_at", "devices"}
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or not isinstance(value["generated_at"], str) or not isinstance(value["devices"], list)):
        raise CatalogError("catalog_invalid")
    try:
        stamp = dt.datetime.fromisoformat(value["generated_at"].replace("Z", "+00:00"))
        if stamp.utcoffset() != dt.timedelta(0):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise CatalogError("catalog_invalid") from None
    seen = set()
    for row in value["devices"]:
        if not isinstance(row, dict) or set(row) != DEVICE_FIELDS:
            raise CatalogError("catalog_invalid")
        expected = _device(row["device_name"], row["platform"], row["credential_alias"], row["admin_access"])
        if expected is None or row != expected or row["device_name"] in seen:
            raise CatalogError("catalog_invalid")
        seen.add(row["device_name"])
    return value


def _open_parent(path: Path) -> tuple[int, str]:
    """Walk an absolute path using directory descriptors, never following links."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or path.name in ("", ".", ".."):
        raise CatalogError("catalog_unavailable")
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
            raise CatalogError("catalog_invalid")
        result[key] = value
    return result


def _read_json(path: Path, maximum: int):
    parent = None
    try:
        parent, name = _open_parent(path)
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise CatalogError("catalog_unavailable")
            if info.st_size > maximum:
                raise CatalogError("catalog_too_large")
            raw = stream.read(maximum + 1)
        if len(raw) > maximum:
            raise CatalogError("catalog_too_large")
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except CatalogError:
        raise
    except (UnicodeError, ValueError, RecursionError):
        raise CatalogError("catalog_invalid") from None
    finally:
        if parent is not None:
            os.close(parent)


def read_catalog(path: Path) -> dict:
    """Read only the bounded, strictly validated, nonsymlink discovery snapshot."""
    try:
        return _validate_catalog(_read_json(Path(path), MAX_CATALOG_BYTES))
    except OSError:
        raise CatalogError("catalog_unavailable") from None


def _read_destination(state: Path, filename: str) -> Path | None:
    try:
        value = _read_json(Path(state) / filename, MAX_CONFIG_BYTES)
    except FileNotFoundError:
        return None
    except OSError:
        raise CatalogError("catalog_unavailable") from None
    if not isinstance(value, dict) or set(value) != {"output"} or not isinstance(value["output"], str):
        raise CatalogError("catalog_invalid")
    output = Path(value["output"])
    if not output.is_absolute() or ".." in output.parts or output.name != "catalog.json":
        raise CatalogError("catalog_invalid")
    # Never export into the private controller tree, including its device keys.
    if output == state or state in output.parents:
        raise CatalogError("catalog_invalid")
    return output


def configured_output(state: Path) -> Path | None:
    """Read the optional private controller exporter configuration."""
    return _read_destination(state, "mcp-export.json")


def remembered_output(state: Path) -> Path | None:
    """Recover the last destination even when exporter configuration is broken."""
    return _read_destination(state, "mcp-export-destination.json")


def write_catalog(path: Path, catalog: dict) -> None:
    """Atomically publish a sanitized catalog in an operator-provisioned directory."""
    raw = (json.dumps(_validate_catalog(catalog), ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if len(raw) > MAX_CATALOG_BYTES:
        raise CatalogError("catalog_too_large")
    _write_atomic(path, raw, 0o644)


def _write_atomic(path: Path, raw: bytes, mode: int) -> None:
    parent = None
    temporary = None
    try:
        parent, name = _open_parent(path)
        try:
            existing = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise CatalogError("catalog_unavailable")
        temporary = ".device-catalog-" + secrets.token_hex(12) + ".tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=parent)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        temporary = None
        os.fsync(parent)
    except OSError:
        raise CatalogError("catalog_unavailable") from None
    finally:
        if parent is not None:
            try:
                if temporary is not None:
                    os.unlink(temporary, dir_fd=parent)
            finally:
                os.close(parent)


def invalidate_catalog(path: Path) -> bool:
    """Withdraw stale regular output safely; never follow or remove a symlink."""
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
    except (OSError, CatalogError):
        return False
    finally:
        if parent is not None:
            os.close(parent)


def publish_catalog(state: Path, records) -> dict:
    """Controller-only publication; remember the destination before writing it.

    The private path-only receipt permits exact cleanup if config is removed or
    malformed. No timer is needed, so idle devices do not expire from discovery.
    ``records`` is lazy and is never called when the exporter is disabled.
    """
    output = previous = None
    try:
        # Try both: a broken config must not hide a known previous destination,
        # and a broken receipt must not hide the configured destination.
        try:
            previous = remembered_output(state)
        finally:
            output = configured_output(state)
        if previous is not None and previous != output and not invalidate_catalog(previous):
            raise CatalogError("catalog_unavailable")
        if output is None:
            return {"ok": True, "catalog_enabled": False}
        receipt = (json.dumps({"output": str(output)}) + "\n").encode()
        _write_atomic(state / "mcp-export-destination.json", receipt, 0o600)
        catalog = build_catalog(records())
        write_catalog(output, catalog)
        return {"ok": True, "catalog_enabled": True, "device_count": len(catalog["devices"]),
                "generated_at": catalog["generated_at"]}
    except Exception:
        # Failures must not undo the controller operation. Withdraw every known
        # destination, including the previous one during a configuration change.
        targets = {path for path in (previous, output) if path is not None}
        try:
            results = [invalidate_catalog(path) for path in targets]
            withdrawn = bool(results) and all(results)
        except Exception:
            withdrawn = False
        raise CatalogError("catalog_export_failed_withdrawn" if withdrawn else "catalog_export_failed") from None
