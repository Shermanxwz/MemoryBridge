#!/usr/bin/env python3
"""Device Bridge: private, per-device OpenSSH onboarding for Windows and Linux. Python stdlib only."""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import selectors
import signal
import secrets
import socket
import ssl
import tarfile
import threading
import io
import subprocess
import sys
import tempfile
import time
import zipfile
from urllib.parse import urlsplit

VERSION = "0.5.0"
ROOT = Path(__file__).resolve().parent
DEFAULT_STATE = Path("/var/lib/device-bridge-controller")
RELAY_USER = "wdb-relay"
RELAY_HOME = Path("/var/lib/wdb-relay")
SSHD_CONFIGURATION = Path("/etc/ssh/sshd_config")
MARKER = "DeviceBridge:v1"
PLATFORMS = ("windows", "linux")
OWNER_FILE = ".device-bridge-owner"
PROBE = "DEVICE_BRIDGE_OK"
NAME_RE = re.compile(r"[a-z][a-z0-9-]{1,31}\Z")
MAX_OUTPUT = 1024 * 1024
POLICY_BEGIN = "# BEGIN DeviceBridge:v1 relay policy"
RELAY_POLICY = POLICY_BEGIN + """
Match User wdb-relay
    AllowTcpForwarding remote
    PermitOpen none
    PermitTunnel no
    AllowAgentForwarding no
    AllowStreamLocalForwarding no
    X11Forwarding no
    PermitTTY no
    ForceCommand /usr/sbin/nologin
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    AuthenticationMethods publickey
    ClientAliveInterval 20
    ClientAliveCountMax 3
# END DeviceBridge:v1 relay policy
"""
# Effective values (sshd -T) that prove the policy above applies to the relay account.
SECURE_POLICY = {"allowtcpforwarding": "remote", "permitopen": "none", "permittunnel": "no",
                 "authenticationmethods": "publickey", "forcecommand": "/usr/sbin/nologin",
                 "allowstreamlocalforwarding": "no", "permittty": "no"}


class BridgeError(Exception):
    pass


def validate_windows_source(mode: str, url: str | None = None) -> None:
    if mode not in ("auto", "system", "standalone"):
        raise BridgeError("Windows OpenSSH must be auto, system or standalone")
    if url is not None:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.fragment or any(ord(character) < 32 for character in url)):
            raise BridgeError("The OpenSSH package mirror must use HTTPS without credentials")


def safe_name(value: str) -> str:
    if not NAME_RE.fullmatch(value):
        raise BridgeError("Device name must be 2-32 lowercase letters/digits/hyphens, starting with a letter")
    return value


def safe_host(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.:-]{0,252}", value):
        raise BridgeError("Invalid relay hostname/IP")
    return value


def valid_port(value: int) -> int:
    if not 1024 <= value <= 65535:
        raise BridgeError("Use an unprivileged port from 1024 to 65535")
    return value


def write_private(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".wdb-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def run(argv: list[str], *, timeout: int = 30, input_text: str | None = None) -> str:
    result = subprocess.run(argv, input=input_text, text=True, capture_output=True, timeout=timeout, check=False)
    if result.returncode:
        # Never echo command arguments: commands may contain confidential data.
        raise BridgeError(f"{Path(argv[0]).name} failed (exit {result.returncode}): {result.stderr[:1000].strip()}")
    return result.stdout


def make_key(path: Path) -> str:
    run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", MARKER, "-f", str(path)])
    return normalize_key(path.with_suffix(path.suffix + ".pub").read_text())


def normalize_key(value: str) -> str:
    fields = value.strip().split()
    if len(fields) < 2 or fields[0] != "ssh-ed25519":
        raise BridgeError("Only Ed25519 public keys are supported")
    try:
        decoded = base64.b64decode(fields[1], validate=True)
    except ValueError as error:
        raise BridgeError("Invalid public key") from error
    if len(decoded) != 51:
        raise BridgeError("Invalid Ed25519 public key length")
    return f"{fields[0]} {fields[1]}"


def relay_authorization(public_key: str, port: int, name: str, *, extra_ports: tuple[int, ...] = ()) -> str:
    safe_name(name)
    valid_port(port)
    public_key = normalize_key(public_key)
    ports = [port]
    for extra in extra_ports:
        valid_port(extra)
        if extra not in ports:
            ports.append(extra)
    listeners = ",".join(f'permitlisten="127.0.0.1:{listen_port}"' for listen_port in ports)
    return (f'restrict,port-forwarding,{listeners},'
            f'command="/usr/sbin/nologin" {public_key} {MARKER}:{name}\n')


def secure_policy(values: dict) -> bool:
    return all(values.get(key) == value for key, value in SECURE_POLICY.items())


def ensure_relay_policy(state: Path, configure: bool) -> bool:
    """Optional explicit, account-scoped sshd policy; validate, back up, reload."""
    connection = f"user={RELAY_USER},host=localhost,addr=127.0.0.1"
    effective = run(["/usr/sbin/sshd", "-T", "-C", connection])
    values = dict(line.split(" ", 1) for line in effective.splitlines() if " " in line)
    if values.get("gatewayports") != "no":
        raise BridgeError("GatewayPorts must already be no; no global forwarding policy was changed")
    if values.get("pubkeyauthentication") != "yes" or values.get("disableforwarding") == "yes":
        raise BridgeError("The existing sshd disallows public keys/forwarding; explicit administrator review required")
    if values.get("usepam") != "yes":
        raise BridgeError("This locked nologin account requires existing UsePAM yes; no global PAM policy was changed")
    if secure_policy(values):
        return False
    if not configure:
        raise BridgeError("Account-scoped relay policy is required. Review README, then use init-relay --configure-sshd")
    configuration = SSHD_CONFIGURATION
    if configuration.is_symlink():
        raise BridgeError("sshd_config is a symlink; explicit administrator review required")
    original = configuration.read_text()
    if POLICY_BEGIN in original or "# BEGIN WindowsDeviceBridge:v1 relay policy" in original:
        raise BridgeError("Managed SSH policy already exists but is not effective; refusing a silent overwrite")
    unit = None
    for candidate_unit in ("ssh.service", "sshd.service"):
        if subprocess.run(["systemctl", "is-active", "--quiet", candidate_unit], capture_output=True).returncode == 0:
            unit = candidate_unit
            break
    if not unit:
        raise BridgeError("No running systemd SSH unit found; configuration was not changed")
    candidate = state / "sshd_config.candidate"
    replacement = original.rstrip() + "\n\n" + RELAY_POLICY
    write_private(candidate, replacement)
    run(["/usr/sbin/sshd", "-t", "-f", str(candidate)])
    # Ordinary management users must retain exactly their prior effective policy.
    for user in ("root", "ubuntu"):
        probe = f"user={user},host=localhost,addr=127.0.0.1"
        before = run(["/usr/sbin/sshd", "-T", "-C", probe])
        after = run(["/usr/sbin/sshd", "-T", "-f", str(candidate), "-C", probe])
        if before != after:
            raise BridgeError("Candidate changes an existing management user's SSH policy; refusing to apply")
    updated = run(["/usr/sbin/sshd", "-T", "-f", str(candidate), "-C", connection])
    if not secure_policy(dict(line.split(" ", 1) for line in updated.splitlines() if " " in line)):
        raise BridgeError("Candidate relay policy did not take effect; earlier Match rules may conflict")
    backup = state / "sshd_config.before-device-bridge"
    if backup.exists():
        raise BridgeError("An SSH configuration rollback already exists; inspect before attempting a new change")
    write_private(backup, original)
    metadata = configuration.stat()
    if configuration.read_text() != original:
        raise BridgeError("sshd_config changed concurrently; nothing was applied")
    try:
        write_private(configuration, replacement, metadata.st_mode & 0o777)
        os.chown(configuration, metadata.st_uid, metadata.st_gid)
        run(["systemctl", "reload", unit])
    except Exception:
        write_private(configuration, original, metadata.st_mode & 0o777)
        os.chown(configuration, metadata.st_uid, metadata.st_gid)
        run(["systemctl", "reload", unit])
        raise
    finally:
        candidate.unlink(missing_ok=True)
    return True


def powershell_command(script: str) -> str:
    if not script.strip() or "\x00" in script:
        raise BridgeError("PowerShell script must be non-empty and contain no NUL")
    wrapped = ("[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false); "
               "$ProgressPreference='SilentlyContinue'; "
               "$ErrorActionPreference='Stop'; $global:LASTEXITCODE=0; try { & {\n"
               + script + "\n}; if (-not $?) { exit 1 }; exit $global:LASTEXITCODE "
               "} catch { [Console]::Error.WriteLine($_.ToString()); exit 1 }")
    encoded = base64.b64encode(wrapped.encode("utf-16le")).decode("ascii")
    # Without an explicit -OutputFormat, a non-interactive -EncodedCommand host whose stderr is
    # redirected (every SSH exec) serializes warnings and progress to stderr as "#< CLIXML".
    command = f"powershell.exe -NoLogo -NoProfile -NonInteractive -OutputFormat Text -EncodedCommand {encoded}"
    if len(command) > 7500:
        raise BridgeError("Script exceeds the Windows command-line limit; push a .ps1 file first, then invoke its path")
    return command


class Controller:
    def __init__(self, state: Path):
        self.state = state.resolve()

    def lock(self):
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.state, 0o700)
        stream = (self.state / ".lock").open("a+")
        os.chmod(self.state / ".lock", 0o600)
        fcntl.flock(stream, fcntl.LOCK_EX)
        return stream

    def settings(self) -> dict:
        try:
            return json.loads((self.state / "relay.json").read_text())
        except FileNotFoundError as error:
            raise BridgeError("Relay is not initialized: run init-relay first") from error

    def record(self, name: str) -> dict:
        try:
            return json.loads((self.state / "devices" / safe_name(name) / "record.json").read_text())
        except FileNotFoundError as error:
            raise BridgeError("Unknown device") from error

    def records(self) -> list[dict]:
        directory = self.state / "devices"
        return [json.loads(p.read_text()) for p in sorted(directory.glob("*/record.json"))]

    def publish_mcp_catalog(self, *, strict: bool = False) -> dict:
        """Refresh optional key-free discovery without undoing device operations."""
        receipt = self.state / "mcp-export-destination.json"
        if not (os.path.lexists(self.state / "mcp-export.json") or os.path.lexists(receipt)):
            if strict:
                raise BridgeError("MCP catalog export is not configured")
            return {"ok": True, "catalog_enabled": False}
        try:
            from device_catalog import publish_catalog
            result = publish_catalog(self.state, self.records)
        except Exception as error:
            withdrawn = str(error) == "catalog_export_failed_withdrawn"
            message = ("MCP device catalog export failed; stale catalog withdrawn"
                       if withdrawn else "MCP device catalog export failed; verify discovery before use")
            if strict:
                raise BridgeError(message) from None
            print("Warning: " + message, file=sys.stderr)
            return {"ok": False, "catalog_enabled": True, "error": "catalog_export_failed"}
        if strict and not result["catalog_enabled"]:
            raise BridgeError("MCP catalog export is not configured")
        return result

    def publish_gui_registry(self, *, strict: bool = False) -> dict:
        """Refresh optional private GUI registry without undoing device operations."""
        receipt = self.state / "gui-export-destination.json"
        if not (os.path.lexists(self.state / "gui-export.json") or os.path.lexists(receipt)):
            if strict:
                raise BridgeError("GUI registry export is not configured")
            return {"ok": True, "gui_registry_enabled": False}
        try:
            from device_gui_registry import publish_gui_registry as _publish_gui_registry
            result = _publish_gui_registry(self.state, self.records)
        except Exception as error:
            withdrawn = str(error) == "gui_registry_export_failed_withdrawn"
            message = ("GUI device registry export failed; stale registry withdrawn"
                       if withdrawn else "GUI device registry export failed; verify GUI MCP before use")
            if strict:
                raise BridgeError(message) from None
            print("Warning: " + message, file=sys.stderr)
            return {"ok": False, "gui_registry_enabled": True, "error": "gui_registry_export_failed"}
        if strict and not result["gui_registry_enabled"]:
            raise BridgeError("GUI registry export is not configured")
        return result

    def init_relay(self, host: str, ssh_port: int, host_key: Path, configure_sshd: bool = False) -> dict:
        if os.geteuid() != 0:
            raise BridgeError("init-relay requires root")
        safe_host(host)
        if not 1 <= ssh_port <= 65535:
            raise BridgeError("Invalid relay SSH port")
        pin = normalize_key(host_key.read_text())
        authorization = RELAY_HOME / ".ssh" / "authorized_keys"
        settings = {"relay_host": host, "relay_port": ssh_port, "relay_user": RELAY_USER,
                    "relay_host_key": pin, "authorized_keys": str(authorization)}
        existing = self.state / "relay.json"
        if existing.exists() and json.loads(existing.read_text()) != settings:
            raise BridgeError("Relay settings already exist and differ; explicit migration required")
        if authorization.exists() and any(line and MARKER not in line for line in authorization.read_text().splitlines()):
            raise BridgeError("Unexpected existing authorizations; refusing to replace them")
        try:
            account = pwd.getpwnam(RELAY_USER)
            if account.pw_dir != str(RELAY_HOME) or account.pw_shell != "/usr/sbin/nologin":
                raise BridgeError("Existing relay account is not managed by this project; refusing to overwrite it")
            if not (RELAY_HOME / OWNER_FILE).exists():
                raise BridgeError("Existing relay account has no project ownership marker")
        except KeyError:
            if RELAY_HOME.exists():
                raise BridgeError("Relay home already exists without the managed account")
        changed_policy = ensure_relay_policy(self.state, configure_sshd)
        try:
            pwd.getpwnam(RELAY_USER)
        except KeyError:
            # No --create-home: skeleton dotfiles would be owned by the tunnel account.
            run(["useradd", "--system", "--no-create-home", "--home-dir", str(RELAY_HOME), "--shell", "/usr/sbin/nologin", RELAY_USER])
            RELAY_HOME.mkdir(mode=0o755)
            write_private(RELAY_HOME / OWNER_FILE, MARKER + "\n", 0o644)
        RELAY_HOME.mkdir(exist_ok=True)
        (RELAY_HOME / ".ssh").mkdir(exist_ok=True)
        # Public-only directory, root-owned so the tunnel account cannot change grants.
        for path in (RELAY_HOME, RELAY_HOME / ".ssh"):
            os.chown(path, 0, 0)
            os.chmod(path, 0o755)
        if not authorization.exists():
            write_private(authorization, "", 0o644)
        write_private(existing, json.dumps(settings, indent=2) + "\n")
        return {"ok": True, "relay_host": host, "relay_port": ssh_port,
                "changed_sshd_account_policy": changed_policy, "restarted_sshd": False}

    def grants(self) -> None:
        settings = self.settings()
        authorization = Path(settings["authorized_keys"])
        current = authorization.read_text() if authorization.exists() else ""
        if any(line and MARKER not in line for line in current.splitlines()):
            raise BridgeError("Unexpected authorized_keys content; refusing to overwrite")
        lines = []
        for row in self.records():
            if not row["enabled"]:
                continue
            gui = row.get("gui") if isinstance(row.get("gui"), dict) else None
            extra = (int(gui["gui_port"]),) if (gui and gui.get("enabled") is True and isinstance(gui.get("gui_port"), int)) else ()
            lines.append(relay_authorization(row["tunnel_public_key"], row["reverse_port"], row["name"], extra_ports=extra))
        write_private(authorization, "".join(lines), 0o644)

    def prepare(self, name: str, output: Path | None, port: int | None, admin: bool,
                platform: str = "windows", *, windows_openssh: str = "auto",
                openssh_download_url: str | None = None) -> dict:
        safe_name(name)
        if platform not in PLATFORMS:
            raise BridgeError("Platform must be windows or linux")
        validate_windows_source(windows_openssh, openssh_download_url)
        settings = self.settings()
        directory = self.state / "devices" / name
        if directory.exists():
            raise BridgeError("Device already exists; do not reuse onboarding keys across computers")
        if output is None:
            output = self.state / "bundles" / (f"{name}-windows.zip" if platform == "windows"
                                               else f"{name}-linux-onboarding.sh")
        used = {row["reverse_port"] for row in self.records()}
        candidates = [valid_port(port)] if port else range(23000, 24000)
        chosen = None
        for candidate in candidates:
            if candidate in used:
                continue
            with socket.socket() as probe:
                try:
                    probe.bind(("127.0.0.1", candidate))
                except OSError:
                    continue
            chosen = candidate
            break
        if chosen is None:
            raise BridgeError("No free reverse port (or requested port is reserved/in use)")
        if output.exists():
            raise BridgeError("Output file exists; refusing to overwrite an onboarding bundle")
        directory.mkdir(mode=0o700, parents=True)
        try:
            manager = make_key(directory / "manager.key")
            tunnel = make_key(directory / "tunnel.key")
            host = make_key(directory / "host.key")
            now = dt.datetime.now(dt.timezone.utc)
            username = "wdb" + hashlib.sha256(name.encode()).hexdigest()[:10]
            config = {"SchemaVersion": 1, "DeviceId": name, "RelayHost": settings["relay_host"],
                      "RelayPort": settings["relay_port"], "RelayUser": settings["relay_user"],
                      "ReversePort": chosen, "LocalPort": 22122,
                      ("WindowsUser" if platform == "windows" else "DeviceUser"): username,
                      "AdminAccess": admin, "CreatedUtc": now.isoformat(),
                      "InstallBeforeUtc": (now + dt.timedelta(days=7)).isoformat()}
            if platform == "linux":
                config = {"SchemaVersion": 1, "Platform": "linux", **{k: v for k, v in config.items() if k != "SchemaVersion"}}
            else:
                config["WindowsOpenSSH"] = windows_openssh
                if openssh_download_url:
                    config["OpenSSHDownloadUrl"] = openssh_download_url
            alias = f"[{settings['relay_host']}]:{settings['relay_port']}"
            # HostKeyAlias avoids hostname-vs-bracket differences at SSH port 22.
            relay_pin = f"wdb-relay {settings['relay_host_key']}\n"
            record = {"name": name, "platform": platform, "enabled": True, "reverse_port": chosen,
                      "device_user": username, "admin_access": admin,
                      "tunnel_public_key": tunnel, "host_public_key": host, "created_utc": now.isoformat()}
            write_private(directory / "record.json", json.dumps(record, indent=2) + "\n")
            write_private(directory / "known_hosts", f"[127.0.0.1]:{chosen} {host}\n")
            files: dict[str, bytes] = {}
            if platform == "windows":
                for path in sorted((ROOT / "windows").rglob("*")):
                    if path.is_file() and path.name != "Bootstrap-Windows.ps1":
                        data = path.read_bytes()
                        if path.suffix == ".cmd":
                            # cmd.exe mis-parses labels/blocks in LF-only batch files.
                            data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
                        files[path.relative_to(ROOT / "windows").as_posix()] = data
            else:
                for script in LINUX_SCRIPTS:
                    files[script] = (ROOT / "linux" / script).read_bytes()
            files.update({"device.json": (json.dumps(config, indent=2) + "\n").encode(),
                          "keys/tunnel.key": (directory / "tunnel.key").read_bytes(),
                          "keys/host.key": (directory / "host.key").read_bytes(),
                          "keys/authorized_keys": (manager + "\n").encode(),
                          "keys/relay_known_hosts": relay_pin.encode()})
            manifest = {"SchemaVersion": 1, "Files": {path: hashlib.sha256(data).hexdigest()
                                                      for path, data in sorted(files.items())}}
            files["manifest.json"] = (json.dumps(manifest, indent=2) + "\n").encode()
            output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, "wb") as stream:
                    if platform == "windows":
                        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
                            for filename, data in files.items():
                                archive.writestr("WindowsDeviceBridge/" + filename, data)
                    else:
                        stream.write(linux_installer(name, files))
                self.grants()
            except Exception:
                output.unlink(missing_ok=True)
                raise
            self.publish_mcp_catalog()
            return {"ok": True, "device": name, "platform": platform, "bundle": str(output.resolve()),
                    "reverse_port": chosen, "admin_access": admin, "relay_pin_alias": alias,
                    "device_command": ("Extract the ZIP and double-click Setup-Windows.cmd" if platform == "windows"
                                       else f"sudo bash {output.name}"),
                    "warning": "Bundle contains private per-device keys. Never publish/upload it to GitHub."}
        except Exception:
            # Keep an incomplete directory for inspection, but revoke any half-created grant.
            record_file = directory / "record.json"
            if record_file.exists():
                row = json.loads(record_file.read_text())
                row["enabled"] = False
                write_private(record_file, json.dumps(row, indent=2) + "\n")
            self.publish_mcp_catalog()
            raise

    def ssh_options(self, name: str) -> list[str]:
        record = self.record(name)
        if not record["enabled"]:
            raise BridgeError("Device is revoked")
        directory = self.state / "devices" / name
        return ["-F", "/dev/null", "-i", str(directory / "manager.key"),
                "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", f"UserKnownHostsFile={directory / 'known_hosts'}", "-o", "GlobalKnownHostsFile=/dev/null",
                "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]

    def execute(self, name: str, script: str, timeout: int = 120) -> dict:
        row = self.record(name)
        target = ["ssh", *self.ssh_options(name), "-p", str(row["reverse_port"]), f"{device_user(row)}@127.0.0.1"]
        if platform_of(row) == "windows":
            result = bounded_process([*target, powershell_command(script)], timeout=timeout)
        else:
            # The script travels on stdin: no argv length limit and no remote quoting layer.
            result = bounded_process([*target, LINUX_SHELL], timeout=timeout, stdin=bash_script(script))
        result.update({"device": name})
        # SSH also uses 255 for transport errors, but a remote program can return
        # 255 itself. Only status's explicit marker probe proves command success.
        if result["exit_code"] == 255:
            result["note"] = "Transport/authentication failure OR remote exit 255; use status to disambiguate"
        return result

    def status(self, name: str) -> dict:
        row = self.record(name)
        response = {"device": name, "platform": platform_of(row), "enabled": row["enabled"],
                    "reverse_port": row["reverse_port"],
                    "tunnel_listening": False, "ssh_banner_seen": False, "command_verified": False}
        if not row["enabled"]:
            return response
        # A verified command also proves the tunnel and SSH handshake. Avoid an
        # abandoned unauthenticated connection that can trigger SSH penalties.
        probe = f"Write-Output '{PROBE}'" if platform_of(row) == "windows" else f"echo {PROBE}"
        result = self.execute(name, probe, timeout=20)
        response["exit_code"] = result["exit_code"]
        if result["exit_code"] == 0 and PROBE in result["stdout"]:
            response.update(tunnel_listening=True, ssh_banner_seen=True, command_verified=True)
            return response
        response["reason"] = "SSH authentication or remote shell execution failed; not classified as device offline"
        # If authentication/command execution fails, retain the lower-level
        # diagnostics without attempting the authenticated probe a second time.
        try:
            with socket.create_connection(("127.0.0.1", row["reverse_port"]), timeout=3) as conn:
                response["tunnel_listening"] = True
                conn.settimeout(3)
                response["ssh_banner_seen"] = conn.recv(256).startswith(b"SSH-")
        except OSError:
            return response
        return response

    def transfer(self, name: str, local: str, remote: str, *, download: bool = False, timeout: int = 300) -> dict:
        row = self.record(name)
        batch = sftp_batch(str(Path(local).expanduser().resolve()), remote, download=download,
                           windows=platform_of(row) == "windows")
        argv = ["sftp", *self.ssh_options(name), "-P", str(row["reverse_port"]), "-b", "-",
                f"{device_user(row)}@127.0.0.1"]
        return bounded_process(argv, timeout=timeout, stdin=batch)

    def windows_retry_bundle(self, name: str, windows_openssh: str, download_url: str) -> bytes:
        """Deliver current installers while retaining an existing pending identity."""
        validate_windows_source(windows_openssh, download_url)
        row = self.record(name)
        if platform_of(row) != "windows" or not row["enabled"]:
            raise BridgeError("Only an active Windows identity can receive a Windows bundle")
        saved_bundle = bundle_path(self.state, row).read_bytes()
        with zipfile.ZipFile(io.BytesIO(saved_bundle)) as archive:
            original = {entry: archive.read("WindowsDeviceBridge/" + entry)
                        for entry in ("device.json", "keys/tunnel.key", "keys/host.key",
                                      "keys/authorized_keys", "keys/relay_known_hosts")}
            original_manifest = json.loads(archive.read("WindowsDeviceBridge/manifest.json"))
        for entry, data in original.items():
            if hashlib.sha256(data).hexdigest() != original_manifest["Files"].get(entry):
                raise BridgeError("Saved Windows identity failed its manifest check")
        config = json.loads(original["device.json"])
        if (config["DeviceId"] != name or config["WindowsUser"] != row["device_user"]
                or config["AdminAccess"] is not row["admin_access"]):
            raise BridgeError("Saved Windows identity does not match its controller record")
        config.setdefault("WindowsOpenSSH", windows_openssh)
        validate_windows_source(config["WindowsOpenSSH"], download_url)
        config["OpenSSHDownloadUrl"] = download_url
        files = {}
        for path in sorted((ROOT / "windows").rglob("*")):
            if path.is_file() and path.name != "Bootstrap-Windows.ps1":
                data = path.read_bytes()
                if path.suffix == ".cmd":
                    data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
                files[path.relative_to(ROOT / "windows").as_posix()] = data
        files.update(original)
        files["device.json"] = (json.dumps(config, indent=2) + "\n").encode()
        manifest = {"SchemaVersion": 1, "Files": {key: hashlib.sha256(value).hexdigest()
                                                  for key, value in sorted(files.items())}}
        files["manifest.json"] = (json.dumps(manifest, indent=2) + "\n").encode()
        with zipfile.ZipFile(io.BytesIO(saved_bundle)) as archive:
            names = archive.namelist()
            if (len(names) == len(files)
                    and set(names) == {"WindowsDeviceBridge/" + key for key in files}
                    and all(archive.read("WindowsDeviceBridge/" + key) == value for key, value in files.items())):
                return saved_bundle
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            for key, value in files.items():
                # Fixed timestamps make repeated delivery byte-for-byte deterministic.
                info = zipfile.ZipInfo("WindowsDeviceBridge/" + key, (2020, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, value)
        return stream.getvalue()

    def enroll(self, name: str, ttl: int) -> dict:
        """Start a one-shot pinned-HTTPS download of the device bundle as a transient systemd unit."""
        row = self.record(name)
        if not row["enabled"]:
            raise BridgeError("Device is revoked")
        if not 60 <= ttl <= ENROLL_MAX_TTL:
            raise BridgeError("TTL must be 60-3600 seconds")
        bundle = bundle_path(self.state, row)
        if not bundle.is_file():
            raise BridgeError("Bundle file not found in the controller bundles directory")
        unit = f"device-bridge-enroll-{name}"
        if subprocess.run(["systemctl", "is-active", "--quiet", unit + ".service"], capture_output=True).returncode == 0:
            raise BridgeError("An enrollment link for this device is already active; wait for it or stop it first")
        subprocess.run(["systemctl", "reset-failed", unit + ".service"], capture_output=True)
        directory = self.state / "enroll" / name
        if directory.exists():
            for child in directory.iterdir():
                child.unlink()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
             "-keyout", str(directory / "key.pem"), "-out", str(directory / "cert.pem"),
             "-days", "1", "-subj", "/CN=device-bridge-enroll", "-addext", "subjectAltName=IP:" + self.settings()["relay_host"]
             if re.fullmatch(r"[0-9.]+", self.settings()["relay_host"]) else "subjectAltName=DNS:" + self.settings()["relay_host"]])
        os.chmod(directory / "key.pem", 0o600)
        der = ssl.PEM_cert_to_DER_cert((directory / "cert.pem").read_text())
        public = run(["openssl", "x509", "-in", str(directory / "cert.pem"), "-pubkey", "-noout"])
        spki_der = base64.b64decode("".join(line for line in public.splitlines() if "-----" not in line))
        spki = base64.b64encode(hashlib.sha256(spki_der).digest()).decode()
        cert_sha256 = hashlib.sha256(der).hexdigest().upper()
        port = None
        for candidate in ENROLL_PORTS:
            with socket.socket() as probe:
                try:
                    probe.bind(("0.0.0.0", candidate))
                except OSError:
                    continue
            port = candidate
            break
        if port is None:
            raise BridgeError("No free enrollment port")
        token = secrets.token_urlsafe(24)
        deadline = time.time() + ttl
        token_file = directory / "token"
        write_private(token_file, token + "\n")
        run(["systemd-run", "--quiet", "--unit", unit, "--collect", f"--property=RuntimeMaxSec={ttl + 30}",
             "--property=NoNewPrivileges=yes", "--property=PrivateTmp=yes",
             sys.executable, "-I", str(Path(__file__).resolve()), "--state-dir", str(self.state),
             "serve-enrollment", name, "--port", str(port), "--deadline", str(int(deadline))])
        expires = dt.datetime.fromtimestamp(deadline, dt.timezone.utc).isoformat()
        return {"ok": True, "device": name, "platform": platform_of(row), "port": port, "expires_utc": expires,
                "single_use": True, "unit": unit,
                **enrollment_commands(row, self.settings()["relay_host"], port, token, spki, cert_sha256),
                "warning": "The command downloads this device's private keys once. Send it only to the device owner; "
                           "it stops working after one download or at expiry."}

    def serve(self, name: str, port: int, deadline: int) -> int:
        row = self.record(name)
        directory = self.state / "enroll" / name
        token_file = directory / "token"
        token = token_file.read_text().strip()
        try:
            return serve_enrollment(directory, bundle_path(self.state, row), port, token, deadline)
        finally:
            for child in directory.iterdir():
                child.unlink()
            directory.rmdir()

    def revoke(self, name: str) -> dict:
        row = self.record(name)
        row["enabled"] = False
        gui = row.get("gui") if isinstance(row.get("gui"), dict) else None
        gui_port = gui.get("gui_port") if (gui and gui.get("enabled") is True and isinstance(gui.get("gui_port"), int)) else None
        if gui is not None:
            gui["enabled"] = False
        write_private(self.state / "devices" / name / "record.json", json.dumps(row, indent=2) + "\n")
        (self.state / "devices" / name / "gui-token").unlink(missing_ok=True)
        self.publish_mcp_catalog()
        self.publish_gui_registry()
        self.grants()
        # Reject future connections AND close the current listener by closing only
        # this device's dedicated sshd connection owner. Never kill the shared user.
        ports_to_close = [row["reverse_port"]] + ([gui_port] if gui_port is not None else [])
        pids: set[str] = set()
        for listen_port in ports_to_close:
            result = run(["ss", "-ltnp", "sport", "=", str(listen_port)])
            pids.update(re.findall(r'"sshd[^\"]*",pid=(\d+)', result))
        for pid in pids:
            try:
                os.kill(int(pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
        try:
            vault = self.vault_unregister(name).get("vault_alias_removed")
        except (BridgeError, OSError, subprocess.SubprocessError) as error:
            vault = f"FAILED, remove it manually: {error}"
        uninstall = ("Run Uninstall-Windows.cmd on the Windows computer" if platform_of(row) == "windows"
                     else "Run sudo /opt/device-bridge/uninstall.sh on the Linux device")
        return {"ok": True, "device": name, "future_connections_revoked": True,
                "closed_listener_processes": len(pids), "device_files_removed": False,
                "vault_alias_removed": vault,
                "note": uninstall + " to remove its service/account/keys"}

    def forget(self, name: str) -> dict:
        """Delete a revoked device's controller state so its name can be onboarded again."""
        row = self.record(name)
        if row["enabled"]:
            raise BridgeError("Revoke the device before forgetting it")
        if row.get("vault_alias"):
            self.vault_unregister(name)
        directory = self.state / "devices" / safe_name(name)
        if directory.is_symlink():
            raise BridgeError("Refusing a symlinked device directory")
        subprocess.run(["systemctl", "stop", f"device-bridge-enroll-{safe_name(name)}"],
                       capture_output=True, timeout=30, check=False)
        bundle = bundle_path(self.state, row)
        if bundle.is_file() and not bundle.is_symlink():
            bundle.unlink()
        for child in directory.iterdir():
            child.unlink()
        directory.rmdir()
        self.publish_mcp_catalog()
        self.publish_gui_registry()
        return {"ok": True, "device": name, "forgotten": True,
                "note": "The name can be prepared again; a new bundle gets new keys"}
    def save(self, row: dict) -> None:
        write_private(self.state / "devices" / safe_name(row["name"]) / "record.json", json.dumps(row, indent=2) + "\n")
        self.publish_mcp_catalog()

    def vault_register(self, name: str) -> dict:
        """Save this device's manager login as a MemoryBridge ssh_exec credential.

        MemoryBridge runs on this host with host networking, so it reaches the
        device through the same loopback reverse port as this controller."""
        row = self.record(name)
        if not row["enabled"]:
            raise BridgeError("Device is revoked; it cannot be registered")
        directory = self.state / "devices" / safe_name(name)
        alias = vault_alias(row)
        value = json.dumps({"host": "127.0.0.1", "port": row["reverse_port"], "username": device_user(row),
                            "private_key": (directory / "manager.key").read_text(),
                            "known_hosts": (directory / "known_hosts").read_text()})
        run(["docker", "exec", "-i", VAULT_CONTAINER, "memorybridge", "vault-put", alias, "--kind", "ssh",
             "--username", device_user(row), "--connector", "ssh_exec", "--stdin", "--replace"],
            input_text=value)
        row["vault_alias"] = alias
        self.save(row)
        shell = ("cmd.exe; use: powershell -NoProfile -Command \"...\"" if platform_of(row) == "windows" else "bash")
        return {"ok": True, "device": name, "vault_alias": alias, "connector": "ssh_exec", "remote_shell": shell}

    def vault_unregister(self, name: str) -> dict:
        row = self.record(name)
        alias = row.get("vault_alias")
        if not alias:
            return {"ok": True, "device": name, "vault_alias": None}
        result = subprocess.run(["docker", "exec", VAULT_CONTAINER, "memorybridge", "vault-remove", alias],
                                capture_output=True, text=True, timeout=30, check=False)
        if result.returncode and "not found" not in (result.stdout + result.stderr).lower():
            raise BridgeError(f"vault-remove failed (exit {result.returncode}): {result.stderr[:300].strip()}")
        row.pop("vault_alias")
        self.save(row)
        return {"ok": True, "device": name, "vault_alias_removed": alias}


def vault_alias(row: dict) -> str:
    return f"device-{safe_name(row['name'])}-{platform_of(row)}"


VAULT_CONTAINER = os.environ.get("DEVICE_BRIDGE_VAULT_CONTAINER", "memorybridge")
ENROLL_PORTS = range(24400, 24500)
ENROLL_MAX_TTL = 3600


def bundle_path(state: Path, row: dict) -> Path:
    name = safe_name(row["name"])
    return state / "bundles" / (f"{name}-windows.zip" if platform_of(row) == "windows" else f"{name}-linux-onboarding.sh")


def enrollment_commands(row: dict, host: str, port: int, token: str, spki: str, cert_sha256: str) -> dict:
    url = f"https://{host}:{port}/{token}"
    if platform_of(row) == "linux":
        # -k only skips CA/hostname checks; --pinnedpubkey is still enforced and is stronger.
        return {"linux_root_shell": f"curl -fsSk --pinnedpubkey 'sha256//{spki}' '{url}' | sudo bash"}
    script = windows_enrollment_script(safe_name(row["name"]), url, cert_sha256)
    # The pin check is a PowerShell script block. PowerShell 7 (.NET) runs certificate callbacks
    # on a thread-pool thread with no runspace, so the handshake fails there; Windows PowerShell
    # 5.1 runs it on the calling thread. Encoding the script pins it to powershell.exe, and the
    # same line then works when pasted into cmd.exe, Windows PowerShell or PowerShell 7.
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    command = f"powershell.exe -NoLogo -NoProfile -OutputFormat Text -EncodedCommand {encoded}"
    if len(command) > WINDOWS_COMMAND_LINE_LIMIT:
        raise BridgeError("Windows enrollment command exceeds the cmd.exe line limit")
    return {"windows_admin_powershell": command}


# cmd.exe accepts 8191 characters per line; keep a margin.
WINDOWS_COMMAND_LINE_LIMIT = 8000


def windows_enrollment_script(name: str, url: str, cert_sha256: str) -> str:
    """Pinned one-shot bundle download and install; requires Windows PowerShell 5.1."""
    return (
        "$ErrorActionPreference='Stop';"
        "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12;"
        f"$pin='{cert_sha256}';"
        f"$d=Join-Path $env:TEMP ('device-bridge-{name}-'+[Guid]::NewGuid().ToString('N'));"
        "$z=$d+'.zip';"
        "$previousCallback=[Net.ServicePointManager]::ServerCertificateValidationCallback;"
        "try{"
        "[Net.ServicePointManager]::ServerCertificateValidationCallback={param($s,$c)"
        "(([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($c.GetRawCertData()))) -replace '-','') -eq $pin};"
        "$client=New-Object Net.WebClient;"
        f"try{{$client.DownloadFile('{url}',$z)}}finally{{$client.Dispose()}}"
        "}finally{[Net.ServicePointManager]::ServerCertificateValidationCallback=$previousCallback};"
        "try{"
        "Expand-Archive -LiteralPath $z -DestinationPath $d -Force;Remove-Item -LiteralPath $z;"
        "& (Join-Path $d 'WindowsDeviceBridge\\Setup-Windows.cmd') --no-pause;"
        "if($LASTEXITCODE -ne 0){throw ('Installer failed (exit '+$LASTEXITCODE+').')};"
        "Remove-Item -LiteralPath $d -Recurse -Force"
        "}catch{throw ('Onboarding did not complete. Private files, if present, were retained for diagnosis at '+$d+' (ZIP: '+$z+'). Protect or remove these keys after retrying. '+$_.Exception.Message)}")


def serve_enrollment(directory: Path, bundle: Path, port: int, token: str, deadline: float) -> int:
    """Serve one bundle exactly once to the exact token path over TLS, then exit."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(directory / "cert.pem", directory / "key.pem")
    data = bundle.read_bytes()
    failures = 0
    with socket.create_server(("0.0.0.0", port), reuse_port=False) as server:
        while time.time() < deadline and failures < 50:
            server.settimeout(max(1.0, min(30.0, deadline - time.time())))
            try:
                raw, _address = server.accept()
            except socket.timeout:
                continue
            try:
                raw.settimeout(10)
                with context.wrap_socket(raw, server_side=True) as conn:
                    request = b""
                    while b"\r\n\r\n" not in request and len(request) < 8192:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        request += chunk
                    line = request.split(b"\r\n", 1)[0].split()
                    if len(line) == 3 and line[0] == b"GET" and secrets.compare_digest(line[1], b"/" + token.encode()):
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n"
                                     b"Cache-Control: no-store\r\nConnection: close\r\n"
                                     b"Content-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data)
                        print(json.dumps({"served": True, "bytes": len(data)}), flush=True)
                        return 0
                    failures += 1
                    conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except (OSError, ssl.SSLError):
                failures += 1
            finally:
                raw.close()
    print(json.dumps({"served": False, "reason": "expired" if failures < 50 else "too many invalid requests"}), flush=True)
    return 1


LINUX_SCRIPTS = ("install.sh", "uninstall.sh", "diagnose.sh")
LINUX_SHELL = "exec /bin/bash --noprofile --norc -s"
MAX_SCRIPT = 1024 * 1024


def platform_of(row: dict) -> str:
    return row.get("platform", "windows")


def device_user(row: dict) -> str:
    return row.get("device_user") or row["windows_user"]


def bash_script(script: str) -> bytes:
    if not script.strip() or "\x00" in script:
        raise BridgeError("Shell script must be non-empty and contain no NUL")
    data = script.encode("utf-8")
    if len(data) > MAX_SCRIPT:
        raise BridgeError("Shell script exceeds 1 MiB; push a file first, then invoke its path")
    return data + (b"" if data.endswith(b"\n") else b"\n")


WINDOWS_DRIVE_PATH = re.compile(r"[A-Za-z]:(?:/|\Z)")


def sftp_batch(local: str, remote: str, *, download: bool, windows: bool) -> bytes:
    """One-line sftp batch. Only the remote path is rewritten for Windows devices."""
    def quote(value: str) -> str:
        if any(char in value for char in ("\x00", "\n", "\r")):
            raise BridgeError("Invalid transfer path")
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if windows:
        # Win32-OpenSSH's SFTP server spells absolute paths /C:/...; the controller's stock
        # OpenSSH sftp treats C:/... as relative and prefixes the remote home directory.
        remote = remote.replace("\\", "/")
        if WINDOWS_DRIVE_PATH.match(remote):
            remote = "/" + remote
    line = f"get {quote(remote)} {quote(local)}" if download else f"put {quote(local)} {quote(remote)}"
    return (line + "\n").encode()


INSTALLER_HEADER = """#!/bin/bash
# DeviceBridge:v1 Linux onboarding installer for device '{name}'.
# PRIVATE: contains this device's SSH keys. Run once with: sudo bash <this file>
# Delete the file after installation. Never upload it anywhere.
set -euo pipefail
# Everything runs inside main, so a truncated download executes nothing.
main() {{
    if [ "$(id -u)" -ne 0 ]; then
        if [ -f "${{BASH_SOURCE[0]:-}}" ] && command -v sudo >/dev/null 2>&1; then
            exec sudo -- /bin/bash "${{BASH_SOURCE[0]}}" "$@"
        fi
        echo "DeviceBridge: run this installer as root (sudo bash <file>)" >&2
        exit 1
    fi
    for tool in base64 sha256sum tar gzip mktemp; do
        command -v "$tool" >/dev/null 2>&1 || {{ echo "DeviceBridge: missing required tool: $tool" >&2; exit 1; }}
    done
    DEVICE_BRIDGE_WORK="$(mktemp -d /tmp/device-bridge-install.XXXXXXXX)"
    local work="$DEVICE_BRIDGE_WORK"
    chmod 0700 "$work"
    trap 'rm -rf -- "$DEVICE_BRIDGE_WORK"' EXIT
    payload > "$work/payload.b64"
    if [ "$(sha256sum < "$work/payload.b64" | cut -d' ' -f1)" != "{digest}" ]; then
        echo "DeviceBridge: installer payload is corrupted (sha256 mismatch); download it again" >&2
        exit 1
    fi
    base64 -d < "$work/payload.b64" | tar -xzf - -C "$work" --no-same-owner --no-same-permissions
    rm -f -- "$work/payload.b64"
    chmod 0700 "$work/DeviceBridge"
    /bin/bash "$work/DeviceBridge/install.sh" "$@" < /dev/null
}}
payload() {{
cat <<'__DEVICE_BRIDGE_PAYLOAD__'
{payload}
__DEVICE_BRIDGE_PAYLOAD__
}}
main "$@"
"""


def linux_installer(name: str, files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
        def add(path: str, data: bytes | None, mode: int) -> None:
            info = tarfile.TarInfo(path)
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mtime = int(time.time())
            if data is None:
                info.type, info.mode = tarfile.DIRTYPE, mode
                archive.addfile(info)
            else:
                info.size, info.mode = len(data), mode
                archive.addfile(info, io.BytesIO(data))
        add("DeviceBridge", None, 0o700)
        add("DeviceBridge/keys", None, 0o700)
        for path, data in sorted(files.items()):
            add("DeviceBridge/" + path, data, 0o700 if path.endswith(".sh") else 0o600)
    encoded = base64.encodebytes(buffer.getvalue()).decode("ascii").rstrip("\n")
    digest = hashlib.sha256((encoded + "\n").encode("ascii")).hexdigest()
    return INSTALLER_HEADER.format(name=safe_name(name), digest=digest, payload=encoded).encode()


def bounded_process(argv: list[str], *, timeout: int, stdin: bytes | None = None) -> dict:
    if not 1 <= timeout <= 3600:
        raise BridgeError("Timeout must be 1-3600 seconds")
    process = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    if stdin:
        # Feed stdin from a thread: a blocking write here could deadlock against a
        # child that fills its stdout pipe before consuming all of its input.
        def feed() -> None:
            try:
                process.stdin.write(stdin)
            except (BrokenPipeError, ValueError, OSError):
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass
        writer = threading.Thread(target=feed, daemon=True)
        writer.start()
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ, "stdout")
    selector.register(process.stderr, selectors.EVENT_READ, "stderr")
    output = {"stdout": bytearray(), "stderr": bytearray()}
    started, length, timed_out, truncated = time.monotonic(), 0, False, False
    try:
        while selector.get_map():
            if time.monotonic() - started >= timeout:
                timed_out = True
                break
            for key, _ in selector.select(timeout=0.1):
                chunk = os.read(key.fileobj.fileno(), 8192)
                if not chunk:
                    selector.unregister(key.fileobj)
                else:
                    remaining = MAX_OUTPUT - length
                    output[key.data].extend(chunk[:remaining])
                    length += min(len(chunk), remaining)
                    if len(chunk) > remaining:
                        truncated = True
                        break
            if truncated:
                break
        # EOF is not process completion: a child may close both pipes and hang.
        if not timed_out and not truncated:
            remaining = max(0, timeout - (time.monotonic() - started))
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True
    finally:
        if process.poll() is None and (timed_out or truncated):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)
        selector.close()
        process.stdout.close()
        process.stderr.close()
    return {"exit_code": 124 if timed_out else (125 if truncated else process.returncode),
            "timed_out": timed_out, "truncated": truncated,
            **{key: value.decode("utf-8", errors="replace") for key, value in output.items()}}


def parser() -> argparse.ArgumentParser:
    app = argparse.ArgumentParser(description=__doc__)
    app.add_argument("--version", action="version", version=VERSION)
    app.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    commands = app.add_subparsers(dest="operation", required=True, metavar="COMMAND",
                                  help="init-relay, prepare, enroll, list, status, exec, push, pull, revoke, forget, "
                                       "vault-register, vault-unregister, bootstrap-configure, bootstrap-command, "
                                       "bootstrap-disable, serve-bootstrap, export-mcp-catalog, "
                                       "gui-enable, gui-disable, gui-status, gui-list, gui-sync, export-gui-registry")
    init = commands.add_parser("init-relay", help="Create a dedicated nologin tunnel account")
    init.add_argument("--host", required=True)
    init.add_argument("--ssh-port", type=int, default=22)
    init.add_argument("--host-key", type=Path, default=Path("/etc/ssh/ssh_host_ed25519_key.pub"))
    init.add_argument("--configure-sshd", action="store_true", help="Explicitly install a validated, backed-up Match User policy and reload SSH")
    prepare = commands.add_parser("prepare", help="Generate a private per-device one-click bundle")
    prepare.add_argument("name")
    prepare.add_argument("--platform", choices=PLATFORMS, default="windows")
    prepare.add_argument("--output", type=Path, help="Default: <state>/bundles/<name>-windows.zip or <name>-linux-onboarding.sh")
    prepare.add_argument("--reverse-port", type=int)
    prepare.add_argument("--admin", action="store_true", help="Explicitly authorize administrator (Windows) / passwordless sudo (Linux)")
    prepare.add_argument("--windows-openssh", choices=("auto", "system", "standalone"), default="auto",
                         help="auto: reuse healthy system OpenSSH, otherwise install pinned standalone Preview")
    prepare.add_argument("--openssh-download-url", help="Optional HTTPS mirror for the pinned Microsoft package")
    prepare.add_argument("--no-vault", action="store_true", help="Do not register the device as a MemoryBridge ssh_exec credential")
    commands.add_parser("list")
    commands.add_parser("export-mcp-catalog", help="Refresh the configured key-free MCP device catalog")
    commands.add_parser("export-gui-registry", help="Refresh the configured private GUI MCP device registry")
    commands.add_parser("gui-list", help="List GUI (cua-driver) status across enrolled devices")
    gui_en = commands.add_parser("gui-enable", help="Enable pinned MIT cua-driver GUI MCP on an enrolled device")
    gui_en.add_argument("name")
    gui_en.add_argument("--gui-port", type=int, help="Optional loopback reverse port (default: auto from 23500-23999)")
    gui_en.add_argument("--local-port", type=int, default=22123, help="Loopback HTTP MCP port on the device (default: 22123)")
    gui_en.add_argument("--permission-mode", choices=("standard", "bounded", "unrestricted"), default="standard")
    gui_en.add_argument("--dangerously-bypass-approvals", action="store_true",
                        help="Required when --permission-mode unrestricted is explicitly chosen")
    gui_en.add_argument("--interactive-user", default="", help="Optional desktop user account for Session 1+ GUI task")
    gui_en.add_argument("--elevated", action="store_true", help="Run Windows interactive GUI task with highest privileges")
    gui_en.add_argument("--allow-script", action="store_true", help="Allow cua-driver run_script tool (blocked by default)")
    gui_en.add_argument("--no-remote-install", action="store_true", help="Only allocate controller port/token without pushing to device")
    gui_dis = commands.add_parser("gui-disable", help="Disable GUI MCP on an enrolled device without touching SSH")
    gui_dis.add_argument("name")
    gui_dis.add_argument("--keep-remote", action="store_true", help="Revoke relay grant/registry only without removing remote tasks")
    gui_dis.add_argument("--allow-auto", action="store_true", help="Do not opt this device out of automatic gui-sync")
    commands.add_parser("gui-status", help="Probe live GUI reverse tunnel and cua-driver HTTP MCP health").add_argument("name")
    gui_syn = commands.add_parser("gui-sync", help="Auto-enable GUI on all online enrolled devices not opted out")
    gui_syn.add_argument("--limit", type=int, default=0, help="Max devices to provision in one run (0 = all online)")
    gui_syn.add_argument("--dry-run", action="store_true", help="Report what would be enabled without modifying devices")
    gui_syn.add_argument("--include-opted-out", action="store_true", help="Also re-enable devices previously disabled manually")
    for operation in ("status", "revoke", "forget", "vault-register", "vault-unregister"):
        commands.add_parser(operation).add_argument("name")
    execute = commands.add_parser("exec")
    execute.add_argument("name")
    scripts = execute.add_mutually_exclusive_group(required=True)
    scripts.add_argument("--script")
    scripts.add_argument("--script-file", type=Path)
    scripts.add_argument("--encoded-script", help="Base64 of UTF-8 script, suitable for MemoryBridge ssh_exec")
    execute.add_argument("--timeout", type=int, default=120)
    enroll = commands.add_parser("enroll", help="One-time pinned HTTPS link: a single command on the new device installs it")
    enroll.add_argument("name")
    enroll.add_argument("--ttl", type=int, default=1800, help="Seconds the link stays valid (60-3600, default 1800)")
    serve = commands.add_parser("serve-enrollment")  # internal: started by enroll via systemd-run
    serve.add_argument("name")
    serve.add_argument("--port", type=int, required=True)
    serve.add_argument("--deadline", type=int, required=True)
    bootstrap = commands.add_parser("bootstrap-configure", help="Configure reusable private Linux and Windows installation commands")
    bootstrap.add_argument("--public-url", required=True, help="HTTPS base URL forwarded to the loopback bootstrap service")
    bootstrap.add_argument("--admin", action="store_true", help="Explicitly grant passwordless sudo to devices installed with this command")
    bootstrap.add_argument("--rotate", action="store_true", help="Invalidate the previous installation command without revoking installed devices")
    bootstrap.add_argument("--max-devices", type=int, default=100)
    bootstrap.add_argument("--windows-openssh", choices=("auto", "system", "standalone"), default="auto",
                           help="Windows dependency policy for newly registered devices (default: auto)")
    commands.add_parser("bootstrap-command", help="Show private reusable Linux and Windows installation commands")
    commands.add_parser("bootstrap-disable", help="Invalidate the reusable installation command; installed devices keep working")
    bootstrap_serve = commands.add_parser("serve-bootstrap", help="Serve reusable onboarding on a loopback HTTP port behind HTTPS")
    bootstrap_serve.add_argument("--host", default="127.0.0.1")
    bootstrap_serve.add_argument("--port", type=int, default=24500)
    for operation in ("push", "pull"):
        transfer = commands.add_parser(operation)
        transfer.add_argument("name")
        transfer.add_argument("local")
        transfer.add_argument("remote")
    return app


def main(argv: list[str] | None = None) -> int:
    # Non-login root shells (MemoryBridge ssh_exec, cron) may lack the sbin directories.
    path = os.environ.get("PATH", "").split(":")
    os.environ["PATH"] = ":".join([*path, *(d for d in ("/usr/local/sbin", "/usr/sbin", "/sbin") if d not in path)])
    args = parser().parse_args(argv)
    controller = Controller(args.state_dir)
    try:
        if args.operation == "init-relay":
            with controller.lock():
                result = controller.init_relay(args.host, args.ssh_port, args.host_key, args.configure_sshd)
        elif args.operation == "prepare":
            with controller.lock():
                result = controller.prepare(args.name, args.output, args.reverse_port, args.admin, args.platform,
                                            windows_openssh=args.windows_openssh,
                                            openssh_download_url=args.openssh_download_url)
                if not args.no_vault:
                    try:
                        result["vault_alias"] = controller.vault_register(args.name)["vault_alias"]
                    except (BridgeError, OSError, subprocess.SubprocessError) as error:
                        result["vault_warning"] = f"Not registered in MemoryBridge ({error}); retry: device-bridge vault-register {args.name}"
        elif args.operation == "list":
            result = [{key: row[key] for key in ("name", "enabled", "reverse_port", "admin_access")}
                      | {"platform": platform_of(row), "vault_alias": row.get("vault_alias")} for row in controller.records()]
        elif args.operation == "export-mcp-catalog":
            with controller.lock():
                result = controller.publish_mcp_catalog(strict=True)
        elif args.operation == "export-gui-registry":
            with controller.lock():
                result = controller.publish_gui_registry(strict=True)
        elif args.operation == "gui-list":
            import device_gui
            result = device_gui.gui_list(controller)
        elif args.operation == "gui-status":
            import device_gui
            result = device_gui.gui_status(controller, args.name)
        elif args.operation == "gui-enable":
            import device_gui
            result = device_gui.gui_enable(
                controller,
                args.name,
                gui_port=args.gui_port,
                local_port=args.local_port,
                permission_mode=args.permission_mode,
                dangerously_bypass_approvals=args.dangerously_bypass_approvals,
                interactive_user=args.interactive_user,
                elevated=args.elevated,
                allow_script=args.allow_script,
                no_remote_install=args.no_remote_install,
            )
        elif args.operation == "gui-disable":
            import device_gui
            with controller.lock():
                result = device_gui.gui_disable(
                    controller,
                    args.name,
                    keep_remote=args.keep_remote,
                    opt_out=not args.allow_auto,
                )
        elif args.operation == "gui-sync":
            import device_gui
            result = device_gui.gui_sync(
                controller,
                limit=args.limit,
                dry_run=args.dry_run,
                include_opted_out=args.include_opted_out,
            )
        elif args.operation == "status":
            result = controller.status(args.name)
        elif args.operation == "exec":
            script = args.script
            if args.script_file:
                script = args.script_file.read_text(encoding="utf-8-sig")
            if args.encoded_script:
                script = base64.b64decode(args.encoded_script, validate=True).decode("utf-8")
            result = controller.execute(args.name, script, args.timeout)
        elif args.operation == "enroll":
            with controller.lock():
                result = controller.enroll(args.name, args.ttl)
        elif args.operation == "serve-enrollment":
            return controller.serve(args.name, args.port, args.deadline)
        elif args.operation.startswith("bootstrap-") or args.operation == "serve-bootstrap":
            import bootstrap
            try:
                if args.operation == "serve-bootstrap":
                    return bootstrap.serve(controller, args.host, args.port)
                if args.operation == "bootstrap-configure":
                    result = bootstrap.configure(controller.state, args.public_url, args.admin,
                                                 args.rotate, args.max_devices, args.windows_openssh)
                elif args.operation == "bootstrap-command":
                    result = bootstrap.commands(bootstrap.load_config(controller.state))
                else:
                    with controller.lock():
                        (controller.state / "bootstrap" / "config.json").unlink(missing_ok=True)
                    result = {"ok": True, "bootstrap_enabled": False,
                              "note": "Previous installation commands are invalid; installed devices remain enabled"}
            except bootstrap.BootstrapError as error:
                # A directly executed bridge.py is __main__; bootstrap imports bridge.
                # Translate its error class so both entry points keep the JSON contract.
                raise BridgeError(str(error)) from error
        elif args.operation in {"push", "pull"}:
            result = controller.transfer(args.name, args.local, args.remote, download=args.operation == "pull")
        elif args.operation in {"vault-register", "vault-unregister"}:
            with controller.lock():
                result = (controller.vault_register if args.operation == "vault-register"
                          else controller.vault_unregister)(args.name)
        elif args.operation == "forget":
            with controller.lock():
                result = controller.forget(args.name)
        else:
            with controller.lock():
                result = controller.revoke(args.name)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return result.get("exit_code", 0) if isinstance(result, dict) else 0
    except (BridgeError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    # Bootstrap imports this module; keep one error class and controller implementation.
    sys.modules.setdefault("bridge", sys.modules[__name__])
    raise SystemExit(main())
