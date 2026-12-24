"""Controller-side GUI (cua-driver) management for Device-Bridge. Python stdlib only."""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

from device_gui_registry import DEFAULT_BLOCKED_TOOLS, PERMISSION_MODES, valid_gui_token

ROOT = Path(__file__).resolve().parent
GUI_PORTS = range(23500, 24000)
DEFAULT_LOCAL_GUI_PORT = 22123
MCP_PROTOCOL_VERSION = "2025-06-18"
WINDOWS_GUI_FILES = (
    "Install-Gui.ps1",
    "Run-Gui.ps1",
    "Run-GuiTunnel.ps1",
    "Uninstall-Gui.ps1",
)
LINUX_GUI_FILES = (
    "install-gui.sh",
    "uninstall-gui.sh",
)


def load_runtime_manifest(platform: str, *, root: Path = ROOT) -> dict:
    if platform not in ("windows", "linux"):
        raise ValueError("GUI runtime platform must be windows or linux")
    manifest_path = root / "gui" / f"{platform}-cua-runtime.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or data.get("SchemaVersion") != 1
        or data.get("Platform") != platform
        or data.get("Architecture") != "x64"
        or not isinstance(data.get("Version"), str)
        or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", data["Version"])
        or not isinstance(data.get("Sha256"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", data["Sha256"])
        or type(data.get("Size")) is not int
        or not 1 <= data["Size"] <= 128 * 1024 * 1024
        or not isinstance(data.get("DownloadUrl"), str)
        or not data["DownloadUrl"].startswith("https://")
        or not isinstance(data.get("Files"), dict)
        or data.get("MainBinary") not in data["Files"]
    ):
        raise ValueError(f"Invalid pinned cua-driver manifest for {platform}")
    return data


def cached_archive_path(state: Path, manifest: dict) -> Path:
    ext = ".zip" if manifest.get("ArchiveType") == "zip" else ".tar.gz"
    return (
        Path(state)
        / "package-cache"
        / f"cua-driver-{manifest['Version']}-{manifest['Platform']}-x64-{manifest['Sha256'][:12]}{ext}"
    )


def ensure_cached_archive(state: Path, platform: str, *, root: Path = ROOT) -> tuple[Path, dict]:
    """Ensure the pinned official cua-driver archive is present and SHA-256 verified in package-cache."""
    manifest = load_runtime_manifest(platform, root=root)
    dest = cached_archive_path(state, manifest)
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if dest.is_file() and not dest.is_symlink():
        if dest.stat().st_size == manifest["Size"]:
            actual = hashlib.sha256(dest.read_bytes()).hexdigest()
            if actual == manifest["Sha256"]:
                return dest, manifest
        dest.unlink()

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".cua-pkg-", dir=dest.parent)
    tmp = Path(tmp_name)
    try:
        os.fchmod(tmp_fd, 0o600)
        req = urllib.request.Request(
            manifest["DownloadUrl"],
            headers={"User-Agent": "DeviceBridge-CuaPackageCache/1.0"},
        )
        hasher = hashlib.sha256()
        total = 0
        with os.fdopen(tmp_fd, "wb") as out, urllib.request.urlopen(req, timeout=180) as resp:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > manifest["Size"]:
                    raise ValueError("Downloaded cua-driver archive exceeded manifest Size")
                hasher.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if total != manifest["Size"] or hasher.hexdigest() != manifest["Sha256"]:
            raise ValueError("Downloaded cua-driver archive failed pinned SHA-256/size verification")
        os.replace(tmp, dest)
        return dest, manifest
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def choose_gui_port(records: list[dict], requested: int | None, existing_gui_port: int | None = None) -> int:
    used: set[int] = set()
    for row in records:
        rp = row.get("reverse_port")
        if isinstance(rp, int):
            used.add(rp)
        gui = row.get("gui")
        if isinstance(gui, dict) and isinstance(gui.get("gui_port"), int):
            used.add(gui["gui_port"])
    if existing_gui_port is not None:
        used.discard(existing_gui_port)

    if requested is not None:
        if not 1024 <= requested <= 65535:
            raise ValueError("GUI port must be between 1024 and 65535")
        if requested in used:
            raise ValueError(f"Requested GUI port {requested} is already assigned")
        candidates = [requested]
    elif existing_gui_port is not None and 1024 <= existing_gui_port <= 65535 and existing_gui_port not in used:
        return existing_gui_port
    else:
        candidates = list(GUI_PORTS)

    for candidate in candidates:
        if candidate in used:
            continue
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", candidate))
            except OSError:
                continue
        return candidate
    raise ValueError("No free GUI reverse port available in 23500-23999")


def _probe_loopback_port(port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def probe_cua_http(port: int, token: str, *, timeout: float = 6.0) -> dict:
    """Probe a cua-driver HTTP MCP listener on 127.0.0.1:<port>/mcp without third-party libs."""
    result = {
        "tunnel_listening": _probe_loopback_port(port, timeout=min(timeout, 2.0)),
        "daemon_ready": False,
        "state": "offline",
        "server_info": None,
        "tool_count": 0,
    }
    if not result["tunnel_listening"]:
        return result

    def post_rpc(payload: dict, session_id: str | None = None):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "Mcp-Protocol-Version": MCP_PROTOCOL_VERSION,
            "Connection": "close",
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/mcp",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            sid = resp.headers.get("Mcp-Session-Id")
            body = json.loads(resp.read(2 * 1024 * 1024).decode("utf-8"))
            return resp.status, sid, body

    try:
        status, sid, init_body = post_rpc({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "device-bridge-probe", "version": "1.0.0"},
            },
        })
        if status != 200 or not isinstance(init_body, dict) or "result" not in init_body:
            result["state"] = "tunnel_open_daemon_unreachable"
            result["error"] = "invalid_initialize_response"
            return result
        result["server_info"] = init_body["result"].get("serverInfo")
        if sid:
            _, _, tools_body = post_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, session_id=sid)
            tools = (tools_body.get("result") or {}).get("tools") or []
            result["tool_count"] = len(tools)
        result["daemon_ready"] = True
        result["state"] = "online"
        return result
    except urllib.error.HTTPError as err:
        result["state"] = "auth_error" if err.code == 401 else "tunnel_open_daemon_unreachable"
        result["error"] = f"http_{err.code}"
        return result
    except (OSError, ValueError, urllib.error.URLError) as err:
        result["state"] = "tunnel_open_daemon_unreachable"
        result["error"] = type(err).__name__
        return result


def build_windows_gui_bundle(
    *,
    device_id: str,
    gui_port: int,
    local_port: int,
    token: str,
    permission_mode: str,
    interactive_user: str,
    elevated: bool,
    manifest: dict,
    root: Path = ROOT,
) -> bytes:
    """Build a deterministic verified ZIP bundle for remote Windows GUI installation."""
    gui_config = {
        "SchemaVersion": 1,
        "ManagedBy": "WindowsDeviceBridgeGui:v1",
        "DeviceId": device_id,
        "GuiPort": gui_port,
        "LocalGuiPort": local_port,
        "PermissionMode": permission_mode,
        "InteractiveUser": interactive_user,
        "Elevated": bool(elevated),
        "CuaVersion": manifest["Version"],
        "CreatedUtc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    files: dict[str, bytes] = {
        "gui.json": (json.dumps(gui_config, indent=2) + "\n").encode("utf-8"),
        "cua-driver-runtime.json": (json.dumps(manifest, indent=2) + "\n").encode("utf-8"),
        "token.txt": (token + "\n").encode("utf-8"),
    }
    for name in WINDOWS_GUI_FILES:
        files[f"scripts/{name}"] = (root / "gui" / "windows" / name).read_bytes()
    pkg_manifest = {
        "SchemaVersion": 1,
        "Files": {rel: hashlib.sha256(data).hexdigest() for rel, data in sorted(files.items())},
    }
    files["gui-manifest.json"] = (json.dumps(pkg_manifest, indent=2) + "\n").encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, data in sorted(files.items()):
            info = zipfile.ZipInfo(rel, (2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
    return buf.getvalue()


def build_linux_gui_bundle(
    *,
    device_id: str,
    gui_port: int,
    local_port: int,
    token: str,
    permission_mode: str,
    interactive_user: str,
    manifest: dict,
    root: Path = ROOT,
) -> bytes:
    """Build a verified tar.gz bundle for remote Linux GUI installation."""
    gui_config = {
        "SchemaVersion": 1,
        "ManagedBy": "DeviceBridgeGui:v1",
        "DeviceId": device_id,
        "GuiPort": gui_port,
        "LocalGuiPort": local_port,
        "PermissionMode": permission_mode,
        "InteractiveUser": interactive_user,
        "CuaVersion": manifest["Version"],
        "CreatedUtc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    files: dict[str, bytes] = {
        "gui.json": (json.dumps(gui_config, indent=2) + "\n").encode("utf-8"),
        "cua-driver-runtime.json": (json.dumps(manifest, indent=2) + "\n").encode("utf-8"),
        "token.txt": (token + "\n").encode("utf-8"),
    }
    for name in LINUX_GUI_FILES:
        files[name] = (root / "gui" / "linux" / name).read_bytes()
    pkg_manifest = {
        "SchemaVersion": 1,
        "Files": {rel: hashlib.sha256(data).hexdigest() for rel, data in sorted(files.items())},
    }
    files["gui-manifest.json"] = (json.dumps(pkg_manifest, indent=2) + "\n").encode("utf-8")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
        for rel, data in sorted(files.items()):
            info = tarfile.TarInfo(rel)
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mtime = 0
            info.size = len(data)
            info.mode = 0o700 if rel.endswith(".sh") else 0o600
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def bootstrap_package_url(state: Path, platform: str) -> str | None:
    """Return the controller's HTTPS vendor package mirror URL when bootstrap is configured."""
    cfg_path = Path(state) / "bootstrap" / "config.json"
    try:
        if cfg_path.is_symlink() or not cfg_path.is_file():
            return None
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        public_url = str(cfg.get("public_url") or "").rstrip("/")
        if not public_url.startswith("https://"):
            return None
        route = "cua-driver-windows-x64.zip" if platform == "windows" else "cua-driver-linux-x64.tar.gz"
        return f"{public_url}/packages/{route}"
    except (OSError, ValueError):
        return None


def _deliver_archive_fast(controller, name: str, platform: str, remote_archive: str, archive_path: Path, manifest: dict) -> str:
    """Fetch public pinned cua-driver archive via fast HTTPS mirror first (SHA-256 verified), falling back to SFTP."""
    from bridge import BridgeError

    urls = []
    mirror = bootstrap_package_url(controller.state, platform)
    if mirror:
        urls.append(("https_mirror", mirror))
    if isinstance(manifest.get("DownloadUrl"), str) and manifest["DownloadUrl"].startswith("https://"):
        urls.append(("https_official", manifest["DownloadUrl"]))

    expected_sha = manifest["Sha256"]
    expected_size = int(manifest["Size"])

    for label, url in urls:
        if platform == "windows":
            dl_ps = (
                "$ErrorActionPreference='Stop'; "
                "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; "
                f"$dest='{remote_archive}'; "
                "$wc=New-Object Net.WebClient; "
                f"try {{ $wc.DownloadFile('{url}', $dest) }} finally {{ $wc.Dispose() }}; "
                f"if ((Get-Item -LiteralPath $dest).Length -ne {expected_size}) {{ Remove-Item -LiteralPath $dest -Force -ErrorAction SilentlyContinue; throw 'size mismatch' }}; "
                f"if ((Get-FileHash -LiteralPath $dest -Algorithm SHA256).Hash -ine '{expected_sha}') {{ Remove-Item -LiteralPath $dest -Force -ErrorAction SilentlyContinue; throw 'sha256 mismatch' }}; "
                "Write-Output 'DL_OK'"
            )
            res = controller.execute(name, dl_ps, timeout=180)
            if res["exit_code"] == 0 and "DL_OK" in res["stdout"]:
                return label
        else:
            dl_sh = (
                "set -euo pipefail; "
                f"curl -fsSL --connect-timeout 15 --max-time 180 -o '{remote_archive}' '{url}'; "
                f"actual=$(sha256sum -- '{remote_archive}' | cut -d' ' -f1); "
                f"size=$(stat -c %s -- '{remote_archive}'); "
                f"if [ \"$size\" -ne {expected_size} ] || [ \"$actual\" != '{expected_sha}' ]; then rm -f -- '{remote_archive}'; exit 1; fi; "
                "echo DL_OK"
            )
            res = controller.execute(name, dl_sh, timeout=200)
            if res["exit_code"] == 0 and "DL_OK" in res["stdout"]:
                return label

    up_pkg = controller.transfer(name, str(archive_path), remote_archive, download=False, timeout=600)
    if up_pkg["exit_code"] != 0:
        raise BridgeError(f"Failed to deliver cua-driver archive via HTTPS or SFTP: {up_pkg['stderr'][:400]}")
    return "sftp"


def _close_port_listeners(run_fn, port: int) -> int:
    result = run_fn(["ss", "-ltnp", "sport", "=", str(port)])
    pids = set(re.findall(r'"sshd[^"]*",pid=(\d+)', result))
    for pid in pids:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
    return len(pids)


def gui_enable(
    controller,
    name: str,
    *,
    gui_port: int | None = None,
    local_port: int = DEFAULT_LOCAL_GUI_PORT,
    permission_mode: str = "standard",
    dangerously_bypass_approvals: bool = False,
    interactive_user: str = "",
    elevated: bool = False,
    allow_script: bool = False,
    no_remote_install: bool = False,
    root: Path = ROOT,
) -> dict:
    from bridge import BridgeError, platform_of, write_private, run

    if permission_mode not in PERMISSION_MODES:
        raise BridgeError("permission-mode must be standard, bounded, or unrestricted")
    if permission_mode == "unrestricted" and not dangerously_bypass_approvals:
        raise BridgeError("permission-mode unrestricted requires explicit --dangerously-bypass-approvals")
    if not 1024 <= local_port <= 65535:
        raise BridgeError("local-port must be between 1024 and 65535")
    if interactive_user and any(ord(c) < 32 or c in "\"'`$;|&<>\n\r" for c in interactive_user):
        raise BridgeError("Invalid interactive user name")

    row_snapshot = None
    with controller.lock():
        row = controller.record(name)
        if not row.get("enabled"):
            raise BridgeError("Device is revoked; cannot enable GUI")
        platform = platform_of(row)
        manifest = load_runtime_manifest(platform, root=root)
        existing_gui = row.get("gui") if isinstance(row.get("gui"), dict) else None
        existing_port = existing_gui.get("gui_port") if existing_gui else None

        try:
            chosen_port = choose_gui_port(controller.records(), gui_port, existing_gui_port=existing_port)
        except ValueError as err:
            raise BridgeError(str(err)) from None

        blocked = [tool for tool in DEFAULT_BLOCKED_TOOLS if not (allow_script and tool == "run_script")]
        device_dir = controller.state / "devices" / name
        token_path = device_dir / "gui-token"
        prior_record = json.loads((device_dir / "record.json").read_text(encoding="utf-8"))
        prior_token = token_path.read_text(encoding="utf-8") if token_path.exists() else None

        token = secrets.token_hex(32)
        if not valid_gui_token(token):
            raise BridgeError("Failed to generate valid GUI token")

        row["gui"] = {
            "enabled": True,
            "auto_opt_out": False,
            "gui_port": chosen_port,
            "local_port": local_port,
            "permission_mode": permission_mode,
            "cua_version": manifest["Version"],
            "blocked_tools": blocked,
            "interactive_user": interactive_user,
            "elevated": bool(elevated),
            "updated_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        }

        write_private(token_path, token + "\n", 0o600)
        write_private(device_dir / "record.json", json.dumps(row, indent=2) + "\n", 0o600)
        controller.grants()
        reg_export = controller.publish_gui_registry()
        row_snapshot = row

    if no_remote_install:
        return {
            "ok": True,
            "device": name,
            "platform": platform,
            "gui_enabled": True,
            "gui_port": chosen_port,
            "local_port": local_port,
            "permission_mode": permission_mode,
            "cua_version": manifest["Version"],
            "remote_installed": False,
            "registry_export": reg_export,
        }

    # Push pinned archive + GUI installer bundle over the existing authenticated Device-Bridge channel.
    try:
        archive_path, manifest = ensure_cached_archive(controller.state, platform, root=root)
        stage_id = secrets.token_hex(8)
        with tempfile.TemporaryDirectory(prefix="wdb-gui-stage-") as td:
            if platform == "windows":
                bundle_file = Path(td) / "gui-bundle.zip"
                bundle_file.write_bytes(build_windows_gui_bundle(
                    device_id=name,
                    gui_port=chosen_port,
                    local_port=local_port,
                    token=token,
                    permission_mode=permission_mode,
                    interactive_user=interactive_user,
                    elevated=elevated,
                    manifest=manifest,
                    root=root,
                ))
                remote_dir = f"C:/ProgramData/WindowsDeviceBridge/workspaces/.gui-stage-{stage_id}"
                prep = controller.execute(
                    name,
                    f"New-Item -ItemType Directory -Path '{remote_dir}' -Force | Out-Null",
                    timeout=30,
                )
                if prep["exit_code"] != 0:
                    raise BridgeError(f"Failed to prepare Windows staging directory: {prep['stderr'][:400]}")
                try:
                    delivery = _deliver_archive_fast(controller, name, "windows", f"{remote_dir}/cua-driver.zip", archive_path, manifest)
                    up_bundle = controller.transfer(name, str(bundle_file), f"{remote_dir}/gui-bundle.zip", download=False, timeout=120)
                    if up_bundle["exit_code"] != 0:
                        raise BridgeError(f"Failed to upload GUI installer bundle: {up_bundle['stderr'][:400]}")
                    install_ps = (
                        f"$stage = '{remote_dir}'; "
                        "$extract = Join-Path $stage 'bundle'; "
                        "Expand-Archive -LiteralPath (Join-Path $stage 'gui-bundle.zip') -DestinationPath $extract -Force; "
                        "& (Join-Path $extract 'scripts\\Install-Gui.ps1') -BundleRoot $extract -ArchivePath (Join-Path $stage 'cua-driver.zip'); "
                        "exit $LASTEXITCODE"
                    )
                    res = controller.execute(name, install_ps, timeout=240)
                    if res["exit_code"] != 0:
                        raise BridgeError(
                            f"Remote Windows GUI install failed (exit {res['exit_code']}): "
                            f"{(res['stderr'] or res['stdout'])[:800].strip()}"
                        )
                finally:
                    controller.execute(
                        name,
                        f"if (Test-Path -LiteralPath '{remote_dir}') {{ Remove-Item -LiteralPath '{remote_dir}' -Recurse -Force -ErrorAction SilentlyContinue }}",
                        timeout=30,
                    )
            else:
                bundle_file = Path(td) / "gui-bundle.tar.gz"
                bundle_file.write_bytes(build_linux_gui_bundle(
                    device_id=name,
                    gui_port=chosen_port,
                    local_port=local_port,
                    token=token,
                    permission_mode=permission_mode,
                    interactive_user=interactive_user,
                    manifest=manifest,
                    root=root,
                ))
                remote_dir = f"/var/lib/device-bridge/home/workspaces/.gui-stage-{stage_id}"
                prep = controller.execute(name, f"mkdir -p '{remote_dir}' && chmod 0700 '{remote_dir}'", timeout=30)
                if prep["exit_code"] != 0:
                    raise BridgeError(f"Failed to prepare Linux staging directory: {prep['stderr'][:400]}")
                try:
                    delivery = _deliver_archive_fast(controller, name, "linux", f"{remote_dir}/cua-driver.tar.gz", archive_path, manifest)
                    up_bundle = controller.transfer(name, str(bundle_file), f"{remote_dir}/gui-bundle.tar.gz", download=False, timeout=120)
                    if up_bundle["exit_code"] != 0:
                        raise BridgeError(f"Failed to upload GUI installer bundle: {up_bundle['stderr'][:400]}")
                    install_sh = (
                        f"set -euo pipefail; mkdir -p '{remote_dir}/bundle' && "
                        f"tar -xzf '{remote_dir}/gui-bundle.tar.gz' -C '{remote_dir}/bundle' && "
                        f"sudo bash '{remote_dir}/bundle/install-gui.sh' '{remote_dir}/bundle' '{remote_dir}/cua-driver.tar.gz'"
                    )
                    res = controller.execute(name, install_sh, timeout=240)
                    if res["exit_code"] != 0:
                        raise BridgeError(
                            f"Remote Linux GUI install failed (exit {res['exit_code']}): "
                            f"{(res['stderr'] or res['stdout'])[:800].strip()}"
                        )
                finally:
                    controller.execute(name, f"rm -rf -- '{remote_dir}'", timeout=30)
    except Exception:
        # Roll back controller grant/record under lock so a failed remote install never leaves a stray grant.
        with controller.lock():
            write_private(device_dir / "record.json", json.dumps(prior_record, indent=2) + "\n", 0o600)
            if prior_token is not None:
                write_private(token_path, prior_token, 0o600)
            else:
                token_path.unlink(missing_ok=True)
            controller.grants()
            try:
                _close_port_listeners(run, chosen_port)
            except Exception:
                pass
            controller.publish_gui_registry()
        raise
    _ = row_snapshot

    # Give the freshly launched GUI tunnel + interactive daemon a short window to come up.
    probe = None
    for _ in range(8):
        probe = probe_cua_http(chosen_port, token, timeout=4.0)
        if probe["daemon_ready"]:
            break
        time.sleep(1.0)

    return {
        "ok": True,
        "device": name,
        "platform": platform,
        "gui_enabled": True,
        "gui_port": chosen_port,
        "local_port": local_port,
        "permission_mode": permission_mode,
        "cua_version": manifest["Version"],
        "remote_installed": True,
        "archive_delivery": delivery,
        "install_output": res["stdout"][:1000].strip(),
        "live_probe": probe,
        "registry_export": reg_export,
    }


def gui_disable(controller, name: str, *, keep_remote: bool = False, opt_out: bool = True) -> dict:
    from bridge import platform_of, write_private, run

    row = controller.record(name)
    platform = platform_of(row)
    gui = row.get("gui") if isinstance(row.get("gui"), dict) else {}
    gui_port = gui.get("gui_port")

    if isinstance(row.get("gui"), dict):
        row["gui"]["enabled"] = False
        row["gui"]["auto_opt_out"] = bool(opt_out)
        row["gui"]["updated_utc"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    else:
        row["gui"] = {"enabled": False, "auto_opt_out": bool(opt_out)}

    device_dir = controller.state / "devices" / name
    write_private(device_dir / "record.json", json.dumps(row, indent=2) + "\n", 0o600)
    (device_dir / "gui-token").unlink(missing_ok=True)
    controller.grants()
    closed = 0
    if isinstance(gui_port, int):
        try:
            closed = _close_port_listeners(run, gui_port)
        except Exception:
            closed = 0
    reg_export = controller.publish_gui_registry()

    remote_removed = False
    remote_note = "kept"
    if not keep_remote and row.get("enabled"):
        try:
            if platform == "windows":
                cmd = (
                    "$u = 'C:\\ProgramData\\WindowsDeviceBridge\\gui\\scripts\\Uninstall-Gui.ps1'; "
                    "if (Test-Path -LiteralPath $u) { & $u -Force; exit $LASTEXITCODE } else { Write-Output 'NOT_INSTALLED' }"
                )
            else:
                cmd = (
                    "if [ -x /opt/device-bridge-gui/uninstall-gui.sh ]; then "
                    "sudo bash /opt/device-bridge-gui/uninstall-gui.sh --force; else echo NOT_INSTALLED; fi"
                )
            res = controller.execute(name, cmd, timeout=60)
            remote_removed = res["exit_code"] == 0
            remote_note = "removed" if remote_removed else f"remote_exit_{res['exit_code']}"
        except Exception as err:
            remote_note = f"unreachable: {err}"

    return {
        "ok": True,
        "device": name,
        "gui_enabled": False,
        "auto_opt_out": bool(opt_out),
        "closed_gui_listeners": closed,
        "remote_cleanup": remote_note,
        "remote_removed": remote_removed,
        "registry_export": reg_export,
    }


def gui_status(controller, name: str) -> dict:
    from bridge import platform_of

    row = controller.record(name)
    platform = platform_of(row)
    gui = row.get("gui") if isinstance(row.get("gui"), dict) else None
    if not row.get("enabled") or not gui or gui.get("enabled") is not True:
        return {
            "ok": True,
            "device": name,
            "platform": platform,
            "gui_enabled": False,
            "state": "disabled",
        }
    token_path = controller.state / "devices" / name / "gui-token"
    if not token_path.is_file():
        return {
            "ok": False,
            "device": name,
            "platform": platform,
            "gui_enabled": True,
            "gui_port": gui.get("gui_port"),
            "state": "missing_token",
        }
    token = token_path.read_text(encoding="utf-8").strip()
    probe = probe_cua_http(int(gui["gui_port"]), token)
    return {
        "ok": True,
        "device": name,
        "platform": platform,
        "gui_enabled": True,
        "gui_port": gui["gui_port"],
        "local_port": gui.get("local_port", DEFAULT_LOCAL_GUI_PORT),
        "permission_mode": gui.get("permission_mode", "standard"),
        "cua_version": gui.get("cua_version"),
        "blocked_tools": gui.get("blocked_tools", list(DEFAULT_BLOCKED_TOOLS)),
        **probe,
    }


def gui_list(controller) -> list[dict]:
    from bridge import platform_of

    items = []
    for row in controller.records():
        gui = row.get("gui") if isinstance(row.get("gui"), dict) else None
        enabled = bool(row.get("enabled") and gui and gui.get("enabled") is True)
        gui_port = gui.get("gui_port") if enabled else None
        items.append({
            "name": row["name"],
            "platform": platform_of(row),
            "device_enabled": bool(row.get("enabled")),
            "gui_enabled": enabled,
            "auto_opt_out": bool(gui.get("auto_opt_out")) if gui else False,
            "gui_port": gui_port,
            "permission_mode": gui.get("permission_mode") if enabled else None,
            "cua_version": gui.get("cua_version") if enabled else None,
            "gui_tunnel_listening": _probe_loopback_port(int(gui_port), timeout=0.5) if gui_port else False,
        })
    return items


def _load_sync_state(state_path: Path) -> dict:
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_sync_state(state_path: Path, data: dict) -> None:
    from bridge import write_private
    write_private(state_path, json.dumps(data, indent=2) + "\n", 0o600)


def gui_sync(
    controller,
    *,
    limit: int = 0,
    dry_run: bool = False,
    include_opted_out: bool = False,
    root: Path = ROOT,
    no_remote_install: bool = False,
) -> dict:
    """Reconcile GUI enablement across all online enrolled devices not explicitly opted out."""
    controller.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = controller.state / ".gui-sync.lock"
    lock_stream = lock_path.open("a+")
    os.chmod(lock_path, 0o600)
    try:
        try:
            fcntl.flock(lock_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": True, "skipped": "already_running", "enabled": [], "failed": [], "deferred": []}

        sync_state_path = controller.state / "gui-sync-state.json"
        sync_state = _load_sync_state(sync_state_path)
        now = time.time()

        already_enabled: list[str] = []
        opted_out: list[str] = []
        deferred: list[dict] = []
        enabled_now: list[dict] = []
        failed: list[dict] = []
        would_enable: list[str] = []

        for row in controller.records():
            name = row["name"]
            if not row.get("enabled"):
                continue
            gui = row.get("gui") if isinstance(row.get("gui"), dict) else None
            if gui and gui.get("enabled") is True:
                already_enabled.append(name)
                if name in sync_state:
                    sync_state.pop(name, None)
                continue
            if gui and gui.get("auto_opt_out") is True and not include_opted_out:
                opted_out.append(name)
                continue
            if not _probe_loopback_port(int(row["reverse_port"]), timeout=1.0):
                deferred.append({"device": name, "reason": "offline"})
                continue
            entry = sync_state.get(name) if isinstance(sync_state.get(name), dict) else None
            if entry and float(entry.get("next_retry_at", 0)) > now and not dry_run:
                deferred.append({"device": name, "reason": "backoff", "failures": entry.get("failures", 0)})
                continue
            if dry_run:
                would_enable.append(name)
                continue
            if limit > 0 and len(enabled_now) + len(failed) >= limit:
                deferred.append({"device": name, "reason": "limit_reached"})
                continue
            try:
                res = gui_enable(controller, name, no_remote_install=no_remote_install, root=root)
                enabled_now.append({
                    "device": name,
                    "gui_port": res.get("gui_port"),
                    "live_state": (res.get("live_probe") or {}).get("state"),
                    "install_output": res.get("install_output", ""),
                })
                sync_state.pop(name, None)
            except Exception as err:
                failures = int((entry or {}).get("failures", 0)) + 1
                backoff_sec = min(3600, 120 * (2 ** min(failures - 1, 5)))
                sync_state[name] = {
                    "failures": failures,
                    "last_error": str(err)[:400],
                    "next_retry_at": now + backoff_sec,
                    "updated_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                }
                failed.append({"device": name, "error": str(err)[:400], "backoff_seconds": backoff_sec})

        if not dry_run:
            _save_sync_state(sync_state_path, sync_state)

        return {
            "ok": len(failed) == 0,
            "dry_run": dry_run,
            "already_enabled": already_enabled,
            "opted_out": opted_out,
            "would_enable": would_enable,
            "enabled": enabled_now,
            "deferred": deferred,
            "failed": failed,
        }
    finally:
        try:
            fcntl.flock(lock_stream, fcntl.LOCK_UN)
        finally:
            lock_stream.close()
