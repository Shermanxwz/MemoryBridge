"""Authenticated, repeatable device onboarding through an existing HTTPS proxy."""
from __future__ import annotations

from collections import deque
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

from bridge import BridgeError, Controller, ROOT, bundle_path, safe_name, write_private
from launchers import linux_command
from windows_bootstrap import windows_command, windows_script
from onboarding_page import render as render_onboarding_page
from windows_packages import cached_package

MAX_BODY = 4096
RATE_LIMIT = 5
RATE_WINDOW = 60
REQUEST_ID = re.compile(r"[a-f0-9]{32}\Z")


class BootstrapError(BridgeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _public_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as error:
        raise BootstrapError("Invalid public HTTPS URL") from error
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or port == 0
            or not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)*/?", parsed.path)):
        raise BootstrapError("Use an HTTPS URL without credentials, query, or fragment")
    # Restrict the authority as well as the path: this URL is put into shell commands.
    if not re.fullmatch(r"[A-Za-z0-9.\[\]:-]+", parsed.netloc):
        raise BootstrapError("Invalid public HTTPS hostname")
    return value.rstrip("/")


def _config_path(state: Path) -> Path:
    return Path(state) / "bootstrap" / "config.json"


def commands(config: dict) -> dict:
    url = f"{config['public_url']}/{config['token']}/install.sh"
    windows_url = f"{config['public_url']}/{config['token']}/install.ps1"
    linux = linux_command(url)
    return {"ok": True, "install_url": url, "linux_shell": linux,
            "setup_url": f"{config['public_url']}/{config['token']}/setup",
            "linux_command_url": f"{config['public_url']}/{config['token']}/linux-command.txt",
            "linux_root_shell": linux, "linux_sudo_shell": linux,
            "windows_install_url": windows_url,
            "windows_setup_cmd_url": f"{config['public_url']}/{config['token']}/install.cmd",
            "windows_admin_powershell": windows_command(windows_url),
            "windows_openssh": config.get("windows_openssh", "auto"),
            "admin_access": config["admin"]}


def windows_batch(config: dict) -> bytes:
    command = windows_command(f"{config['public_url']}/{config['token']}/install.ps1")
    return ("@echo off\r\n" + command + "\r\n"
            "set \"DEVICE_BRIDGE_EXIT=%ERRORLEVEL%\"\r\n"
            "if not \"%DEVICE_BRIDGE_EXIT%\"==\"0\" echo DeviceBridge installation did not complete.\r\n"
            "pause\r\nexit /b %DEVICE_BRIDGE_EXIT%\r\n").encode("ascii")


def load_config(state: Path) -> dict:
    path = _config_path(state)
    try:
        if path.is_symlink() or path.parent.is_symlink():
            raise BootstrapError("Bootstrap configuration is not a regular file", 503)
        config = json.loads(path.read_text())
        config["public_url"] = _public_url(config["public_url"])
        config.setdefault("windows_openssh", "auto")
        if (not re.fullmatch(r"[A-Za-z0-9_-]{43}", config["token"])
                or type(config["admin"]) is not bool
                or type(config["max_devices"]) is not int
                or not 1 <= config["max_devices"] <= 1000
                or config["windows_openssh"] not in ("auto", "system", "standalone")):
            raise ValueError("invalid configuration")
        return config
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise BootstrapError("Bootstrap is not configured or has been disabled", 503) from error


def configure(state: Path, public_url: str, admin: bool = False, rotate: bool = False,
              max_devices: int = 100, windows_openssh: str = "auto") -> dict:
    public_url = _public_url(public_url)
    if type(admin) is not bool or type(max_devices) is not int or not 1 <= max_devices <= 1000:
        raise BootstrapError("max_devices must be 1-1000; admin must be an explicit boolean")
    if windows_openssh not in ("auto", "system", "standalone"):
        raise BootstrapError("Windows OpenSSH must be auto, system or standalone")
    state = Path(state)
    with Controller(state).lock():
        path = _config_path(state)
        if path.is_symlink() or path.parent.is_symlink():
            raise BootstrapError("Refusing a symlinked bootstrap configuration")
        previous = load_config(state) if path.exists() and not rotate else None
        # A capability for ordinary onboarding must never silently gain sudo powers.
        token = (previous["token"] if previous and previous["admin"] == admin
                 else secrets.token_urlsafe(32))
        config = {"public_url": public_url, "token": token, "admin": admin, "max_devices": max_devices,
                  "windows_openssh": windows_openssh}
        result = commands(config)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        write_private(path, json.dumps(config, indent=2) + "\n")
    return result


def bootstrap_script(config: dict) -> bytes:
    template = (ROOT / "linux" / "bootstrap.sh").read_text()
    return template.replace("@REGISTER_URL@", shlex.quote(
        f"{config['public_url']}/{config['token']}/register")).replace(
            "@ADMIN_ACCESS@", "true" if config["admin"] else "false").encode()


class BootstrapService:
    def __init__(self, controller: Controller):
        self.controller = controller
        self.attempts: deque[float] = deque()

    def _check_rate(self) -> None:
        now = time.monotonic()
        while self.attempts and self.attempts[0] <= now - RATE_WINDOW:
            self.attempts.popleft()
        if len(self.attempts) >= RATE_LIMIT:
            raise BootstrapError("Registration rate limit reached; retry later", 429)
        self.attempts.append(now)

    def register(self, request_id: str, hostname: str, *, token: str | None = None,
                 platform: str = "linux") -> bytes:
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise BootstrapError("request_id must contain 32 lowercase hexadecimal characters")
        if not isinstance(hostname, str) or not 1 <= len(hostname) <= 253 or "\x00" in hostname:
            raise BootstrapError("Invalid device hostname")
        if platform not in ("linux", "windows"):
            raise BootstrapError("Platform must be linux or windows")
        controller = self.controller
        with controller.lock():
            config = load_config(controller.state)
            if token is not None and not hmac.compare_digest(token, config["token"]):
                raise BootstrapError("Not found", 404)
            requests = controller.state / "bootstrap" / "requests"
            if requests.is_symlink():
                raise BootstrapError("Invalid controller request directory", 503)
            requests.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(requests, 0o700)
            receipt_path = requests / (request_id + ".json")
            if receipt_path.is_symlink():
                raise BootstrapError("Invalid registration receipt", 503)
            new_request = not receipt_path.exists()
            if not new_request:
                try:
                    receipt = json.loads(receipt_path.read_text())
                    name = safe_name(receipt["name"])
                    created = receipt["created"]
                    if type(created) is not bool:
                        raise ValueError("invalid receipt")
                except (ValueError, TypeError, KeyError) as error:
                    raise BootstrapError("Invalid registration receipt", 503) from error
                if receipt.get("platform", "linux") != platform:
                    raise BootstrapError("This request ID belongs to a different platform", 409)
            else:
                if len(controller.records()) >= config["max_devices"]:
                    raise BootstrapError("Device limit reached; contact the controller administrator", 429)
                self._check_rate()
                host_part = re.sub(r"[^a-z0-9-]", "-", hostname.lower()).strip("-")[:12] or "device"
                suffix = request_id[:10]
                name = f"{platform}-{host_part}-{suffix}"
                # Never reuse an unrelated identity even for colliding request-id prefixes.
                while (controller.state / "devices" / name).exists():
                    name = f"{platform}-{host_part}-{secrets.token_hex(5)}"
                receipt = {"name": name, "platform": platform, "created": False, "attempted": True}
                created = False
                write_private(receipt_path, json.dumps(receipt) + "\n")
            device_dir = controller.state / "devices" / name
            if not new_request and not (device_dir / "record.json").is_file():
                # Even a crash before the completion flag must not erase a tombstone.
                # If prepare was never reached, fail closed and require administrator review.
                raise BootstrapError("This registration no longer has a device record; contact the controller administrator", 409)
            if not device_dir.exists():
                controller.prepare(name, None, None, config["admin"], platform=platform,
                                   windows_openssh=config["windows_openssh"],
                                   openssh_download_url=f"{config['public_url']}/packages/openssh.zip")
            row = controller.record(name)
            if row.get("platform", "windows") != platform:
                raise BootstrapError("The registered device belongs to a different platform", 409)
            if row["admin_access"] != config["admin"]:
                raise BootstrapError("This pending device has a different access mode; contact the controller administrator", 409)
            if not row["enabled"]:
                raise BootstrapError("This device is revoked; its old registration cannot be reused", 409)
            bundle = bundle_path(controller.state, row)
            if not bundle.is_file() or bundle.is_symlink():
                raise BootstrapError("Registration did not finish; contact the controller administrator", 409)
            # A reserved receipt may survive a process crash after prepare completed.
            # Refresh grants before marking it complete and serving its existing keys.
            if not created:
                controller.grants()
                receipt["created"] = True
                write_private(receipt_path, json.dumps(receipt) + "\n")
            warning = b""
            if not row.get("vault_alias"):
                try:
                    controller.vault_register(name)
                except (BridgeError, OSError, subprocess.SubprocessError):
                    # No raw exception: Docker/connector errors can contain sensitive values.
                    if platform == "windows":
                        raise BootstrapError("MemoryBridge registration is pending; retry the same installation command", 503) from None
                    message = ("DeviceBridge: MemoryBridge registration pending; run "
                               f"device-bridge vault-register {name} on the controller.")
                    warning = ("printf '%s\\n' " + shlex.quote(message) + " >&2\n").encode()
            if platform == "windows":
                # Refresh only delivery code; retry identity, keys and expiry stay unchanged.
                return controller.windows_retry_bundle(
                    name, config["windows_openssh"],
                    f"{config['public_url']}/packages/openssh.zip")
            return warning + bundle.read_bytes()


class BootstrapHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, address: tuple[str, int], service: BootstrapService):
        self.service = service
        super().__init__(address, BootstrapHandler)

    def handle_error(self, request, client_address):
        # The default traceback can disclose request data or a private controller path.
        pass


class BootstrapHandler(BaseHTTPRequestHandler):
    server_version = "DeviceBridge"
    sys_version = ""
    timeout = 15

    def log_message(self, format, *args):
        # The path is an owner enrollment capability; never put it into access logs.
        pass

    def _send(self, status: int, body: bytes, content_type: str = "text/plain; charset=utf-8",
              *, download_name: str | None = None, csp: str | None = None) -> None:
        self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if download_name is not None:
                self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if csp is not None:
                self.send_header("Content-Security-Policy", csp)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_file(self, path: Path, content_type: str) -> None:
        self.close_connection = True
        try:
            size = path.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Connection", "close")
            self.end_headers()
            with path.open("rb") as stream:
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _authorize(self, route: str) -> dict:
        config = load_config(self.server.service.controller.state)
        parsed = urlsplit(self.path)
        base = urlsplit(config["public_url"]).path.rstrip("/")
        expected = f"{base}/{config['token']}/{route}"
        if parsed.query or parsed.fragment or not hmac.compare_digest(parsed.path.encode(), expected.encode()):
            raise BootstrapError("Not found", 404)
        return config

    def do_GET(self):
        try:
            route = urlsplit(self.path).path.rsplit("/", 1)[-1]
            if route == "openssh.zip":
                config = load_config(self.server.service.controller.state)
                parsed = urlsplit(self.path)
                expected = urlsplit(config["public_url"]).path.rstrip("/") + "/packages/openssh.zip"
                if parsed.path != expected or parsed.query or parsed.fragment:
                    raise BootstrapError("Not found", 404)
                # Public vendor bits only: never put an enrollment capability in device.json.
                self._send(200, cached_package(self.server.service.controller.state), "application/zip")
                return
            if route in ("cua-driver-windows-x64.zip", "cua-driver-linux-x64.tar.gz"):
                config = load_config(self.server.service.controller.state)
                parsed = urlsplit(self.path)
                expected = urlsplit(config["public_url"]).path.rstrip("/") + f"/packages/{route}"
                if parsed.path != expected or parsed.query or parsed.fragment:
                    raise BootstrapError("Not found", 404)
                import device_gui
                plat = "windows" if route.endswith(".zip") else "linux"
                archive_path, _manifest = device_gui.ensure_cached_archive(self.server.service.controller.state, plat)
                ctype = "application/zip" if plat == "windows" else "application/gzip"
                self._send_file(archive_path, ctype)
                return
            if route not in ("install.sh", "install.ps1", "install.cmd", "linux-command.txt", "setup"):
                raise BootstrapError("Not found", 404)
            config = self._authorize(route)
            if route == "setup":
                body, csp = render_onboarding_page(commands(config), config["windows_openssh"])
                self._send(200, body, "text/html; charset=utf-8", csp=csp)
            elif route == "install.ps1":
                self._send(200, windows_script(config), "text/plain; charset=utf-8")
            elif route == "install.cmd":
                self._send(200, windows_batch(config), "application/octet-stream",
                           download_name="DeviceBridge-Setup.cmd")
            elif route == "linux-command.txt":
                command = linux_command(f"{config['public_url']}/{config['token']}/install.sh")
                self._send(200, (command + "\n").encode())
            else:
                self._send(200, bootstrap_script(config), "text/x-shellscript; charset=utf-8")
        except BootstrapError as error:
            self._send(error.status, (str(error) + "\n").encode())
        except Exception:
            self._send(503, b"Bootstrap is temporarily unavailable\n")

    def do_POST(self):
        try:
            config = self._authorize("register")
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].isdigit():
                raise BootstrapError("A single Content-Length header is required", 411)
            length = int(lengths[0])
            if not 1 <= length <= MAX_BODY:
                raise BootstrapError("Registration request is too large", 413)
            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise BootstrapError("Use application/x-www-form-urlencoded", 415)
            body = self.rfile.read(length)
            if len(body) != length:
                raise BootstrapError("Incomplete registration request")
            try:
                fields = parse_qs(body.decode("utf-8"), strict_parsing=True,
                                  keep_blank_values=True, max_num_fields=3)
            except (UnicodeError, ValueError) as error:
                raise BootstrapError("Invalid registration request") from error
            if (set(fields) not in ({"request_id", "hostname"}, {"request_id", "hostname", "platform"})
                    or any(len(value) != 1 for value in fields.values())):
                raise BootstrapError("Supply request_id, hostname and optional platform exactly once")
            platform = fields.get("platform", ["linux"])[0]
            data = self.server.service.register(fields["request_id"][0], fields["hostname"][0],
                                                token=config["token"], platform=platform)
            self._send(200, data, "application/zip" if platform == "windows" else "text/x-shellscript; charset=utf-8")
        except BootstrapError as error:
            self._send(error.status, (str(error) + "\n").encode())
        except TimeoutError:
            self._send(408, b"Registration request timed out\n")
        except Exception:
            self._send(503, b"Registration did not complete; retry using the same request ID\n")


def make_server(controller: Controller, host: str = "127.0.0.1", port: int = 24500) -> ThreadingHTTPServer:
    # This cleartext HTTP service must remain behind the local HTTPS reverse proxy.
    if host not in ("127.0.0.1", "localhost"):
        raise BootstrapError("Bootstrap HTTP must bind to loopback behind an HTTPS proxy")
    load_config(controller.state)
    return BootstrapHTTPServer((host, port), BootstrapService(controller))


def serve(controller: Controller, host: str = "127.0.0.1", port: int = 24500) -> int:
    with make_server(controller, host, port) as server:
        server.serve_forever(poll_interval=0.5)
    return 0
