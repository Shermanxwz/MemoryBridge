#!/usr/bin/env python3
"""Keep a loopback-only SSH SOCKS endpoint in CloudDrive's network namespace.

No backup, retention, CloudDrive setting, or relay authorization is changed here.
The only child is an SSH client with a pinned server key and no remote session.
"""
from __future__ import annotations

import argparse
import dataclasses
import ipaddress
import json
import logging
import os
import re
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

DEFAULT_CONFIG = Path('/etc/memorybridge-clouddrive-proxy/config.json')
POLL_SECONDS = 2.0
INSPECT_TIMEOUT = 4.0
STOP_TIMEOUT = 3.0
RETRY_INITIAL = 2.0
RETRY_MAX = 60.0
STABLE_SECONDS = 60.0
LOG = logging.getLogger('memorybridge-clouddrive-proxy')


class ConfigurationError(ValueError):
    pass


class NamespaceUnavailable(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class Config:
    container: str
    relay_host: str
    relay_port: int
    relay_user: str
    bind_port: int
    identity_file: Path
    known_hosts_file: Path


@dataclasses.dataclass(frozen=True)
class Target:
    pid: int
    start_ticks: int
    netns_inode: int


def _protected_file(path: Path, *, private: bool, owner_uid: int) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ConfigurationError('required file unavailable') from exc
    if not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid:
        raise ConfigurationError('file must be regular and owned by the service user')
    forbidden = 0o077 if private else 0o022
    if info.st_mode & forbidden:
        raise ConfigurationError('unsafe file permissions')


def load_config(path: Path, *, owner_uid: int = 0) -> Config:
    """Reject option injection, mutable credentials, and paths outside the config dir."""
    if not path.is_absolute():
        raise ConfigurationError('configuration path must be absolute')
    _protected_file(path, private=True, owner_uid=owner_uid)
    directory = path.parent
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner_uid or info.st_mode & 0o022:
        raise ConfigurationError('unsafe configuration directory')
    if directory.resolve() != directory:
        raise ConfigurationError('symlinked configuration directory')
    try:
        if path.stat().st_size > 16384:
            raise ConfigurationError('configuration too large')
        value = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ConfigurationError('invalid configuration') from exc
    fields = {'container', 'relay_host', 'relay_port', 'relay_user', 'bind_port',
              'identity_file', 'known_hosts_file'}
    if not isinstance(value, dict) or set(value) != fields:
        raise ConfigurationError('unexpected configuration fields')
    if not isinstance(value['container'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', value['container']):
        raise ConfigurationError('invalid container name')
    host = value['relay_host']
    if not isinstance(host, str) or len(host) > 253:
        raise ConfigurationError('invalid relay host')
    try:
        address = ipaddress.ip_address(host)
        if address.is_unspecified or address.is_multicast or address.is_loopback:
            raise ConfigurationError('invalid relay address')
    except ValueError as exc:
        if isinstance(exc, ConfigurationError):
            raise
        if not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?', host):
            raise ConfigurationError('invalid relay hostname') from exc
        if any(not label or len(label) > 63 or label.startswith('-') or label.endswith('-')
               for label in host.split('.')):
            raise ConfigurationError('invalid relay hostname')
    user = value['relay_user']
    if not isinstance(user, str) or not re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', user):
        raise ConfigurationError('invalid relay user')
    for name in ('relay_port', 'bind_port'):
        if type(value[name]) is not int or not 1 <= value[name] <= 65535:
            raise ConfigurationError('invalid TCP port')
    paths = {}
    for name in ('identity_file', 'known_hosts_file'):
        raw = value[name]
        if not isinstance(raw, str):
            raise ConfigurationError('invalid credential path')
        credential = Path(raw)
        if not credential.is_absolute() or credential.parent != directory or credential.name in ('', '.', '..'):
            raise ConfigurationError('credential path outside configuration directory')
        _protected_file(credential, private=name == 'identity_file', owner_uid=owner_uid)
        paths[name] = credential
    return Config(**{**value, **paths})


def process_start_ticks(pid: int) -> int:
    # The comm field may contain spaces or ')'; the closing ')' precedes field 3.
    value = Path(f'/proc/{pid}/stat').read_text()
    fields = value[value.rfind(')') + 2:].split()
    if len(fields) < 20:
        raise NamespaceUnavailable('invalid process identity')
    return int(fields[19])


def process_target(pid: int) -> Target:
    before = process_start_ticks(pid)
    inode = os.stat(f'/proc/{pid}/ns/net').st_ino
    after = process_start_ticks(pid)
    if before != after:
        raise NamespaceUnavailable('container process changed')
    return Target(pid, before, inode)


def parse_container_state(value: object) -> int | None:
    if not isinstance(value, dict):
        raise NamespaceUnavailable('invalid Docker response')
    if value.get('Running') is not True or value.get('Restarting') is True:
        return None
    pid = value.get('Pid')
    if type(pid) is not int or pid <= 1:
        raise NamespaceUnavailable('invalid container PID')
    return pid


def inspect_target(container: str) -> Target | None:
    env = os.environ.copy()
    for name in ('DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH', 'DOCKER_CONFIG'):
        env.pop(name, None)
    result = subprocess.run(
        ['/usr/bin/docker', '--host', 'unix:///var/run/docker.sock', 'inspect',
         '--format', '{{json .State}}', container],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, timeout=INSPECT_TIMEOUT, check=False, env=env,
    )
    if result.returncode != 0 or len(result.stdout) > 16384:
        raise NamespaceUnavailable('Docker inspect unavailable')
    try:
        pid = parse_container_state(json.loads(result.stdout))
        return process_target(pid) if pid is not None else None
    except (ValueError, OSError) as exc:
        raise NamespaceUnavailable('container namespace unavailable') from exc


def pin_namespace(target: Target) -> int:
    descriptor = os.open(f'/proc/{target.pid}/ns/net', os.O_RDONLY | os.O_CLOEXEC)
    try:
        # Pin the opened namespace, then prove that the inspected process still owns it.
        if os.fstat(descriptor).st_ino != target.netns_inode or process_target(target.pid) != target:
            raise NamespaceUnavailable('container changed before SSH launch')
        if target.netns_inode == os.stat('/proc/self/ns/net').st_ino:
            raise NamespaceUnavailable('refusing the supervisor host network namespace')
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def ssh_command(config: Config, target: Target, namespace_fd: int) -> list[str]:
    return [
        '/usr/bin/nsenter', '--target', str(target.pid), f'--net=/proc/self/fd/{namespace_fd}',
        '/usr/bin/ssh', '-F', '/dev/null', '-N', '-T',
        '-D', f'127.0.0.1:{config.bind_port}', '-p', str(config.relay_port),
        '-l', config.relay_user, '-i', str(config.identity_file),
        '-o', f'UserKnownHostsFile={config.known_hosts_file}',
        '-o', 'GlobalKnownHostsFile=/dev/null',
        '-o', 'StrictHostKeyChecking=yes', '-o', 'HostKeyAlgorithms=ssh-ed25519',
        '-o', 'IdentitiesOnly=yes', '-o', 'IdentityAgent=none',
        '-o', 'BatchMode=yes', '-o', 'PasswordAuthentication=no',
        '-o', 'KbdInteractiveAuthentication=no', '-o', 'PreferredAuthentications=publickey',
        '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=2',
        '-o', 'ExitOnForwardFailure=yes', '-o', 'ConnectTimeout=10',
        '-o', 'ConnectionAttempts=1', '-o', 'UpdateHostKeys=no',
        '-o', 'ForwardAgent=no', '-o', 'ForwardX11=no', '-o', 'RequestTTY=no',
        '-o', 'ControlMaster=no', '-o', 'ControlPath=none', '-o', 'ControlPersist=no',
        '-o', 'ProxyCommand=none', '-o', 'ProxyJump=none', '-o', 'LogLevel=ERROR',
        '--', config.relay_host,
    ]


def spawn_ssh(config: Config, target: Target) -> subprocess.Popen:
    descriptor = pin_namespace(target)
    try:
        return subprocess.Popen(
            ssh_command(config, target, descriptor), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(descriptor,), start_new_session=True,
        )
    finally:
        os.close(descriptor)


def stop_child(child: subprocess.Popen, timeout: float = STOP_TIMEOUT) -> None:
    """Kill only this supervisor's dedicated process group, then reap its leader."""
    if child.poll() is None:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait(timeout=timeout)
    else:
        child.wait()


class Supervisor:
    def __init__(self, config: Config, *, spawn: Callable = spawn_ssh, stop: Callable = stop_child):
        self.config = config
        self.spawn = spawn
        self.stop = stop
        self.child = None
        self.target = None
        self.retry_at = 0.0
        self.failures = 0
        self.started_at = 0.0

    def _defer(self, now: float) -> None:
        self.failures += 1
        delay = min(RETRY_MAX, RETRY_INITIAL * 2 ** min(self.failures - 1, 10))
        self.retry_at = now + delay
        LOG.warning('ssh_retry delay_seconds=%d', delay)

    def close(self) -> None:
        if self.child is not None:
            child, self.child = self.child, None
            self.stop(child)
        self.target = None

    def reconcile(self, target: Target | None, now: float) -> None:
        if target != self.target:
            self.close()
            self.target = target
            self.failures = 0
            self.retry_at = now
            if target is not None:
                LOG.info('container_namespace_ready pid=%d', target.pid)
        if target is None:
            return
        if self.child is not None:
            code = self.child.poll()
            if code is None:
                if now - self.started_at >= STABLE_SECONDS:
                    self.failures = 0
                return
            self.child.wait()
            self.child = None
            LOG.warning('ssh_exited status=%d', code)
            self._defer(now)
        if now < self.retry_at:
            return
        try:
            self.child = self.spawn(self.config, target)
            self.started_at = now
            LOG.info('ssh_started pid=%d container_pid=%d', self.child.pid, target.pid)
        except (OSError, NamespaceUnavailable, subprocess.SubprocessError) as exc:
            # Never include subprocess output, URLs, credential values, or exception text.
            LOG.warning('ssh_start_failed class=%s', type(exc).__name__)
            self._defer(now)


def run(config: Config, stopped: threading.Event, *, inspect: Callable = inspect_target) -> None:
    supervisor = Supervisor(config)
    unavailable = False
    try:
        while not stopped.is_set():
            try:
                target = inspect(config.container)
                unavailable = False
            except (OSError, NamespaceUnavailable, subprocess.SubprocessError) as exc:
                target = None
                if not unavailable:
                    LOG.warning('container_unavailable class=%s', type(exc).__name__)
                    unavailable = True
            if stopped.is_set():
                break
            supervisor.reconcile(target, time.monotonic())
            stopped.wait(POLL_SECONDS)
    finally:
        supervisor.close()
        LOG.info('supervisor_stopped')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    parser.add_argument('--check-config', action='store_true')
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if os.geteuid() != 0:
        LOG.error('root_required_for_container_network_namespace')
        return 2
    try:
        config = load_config(arguments.config)
    except (OSError, ConfigurationError) as exc:
        LOG.error('configuration_rejected class=%s', type(exc).__name__)
        return 2
    if arguments.check_config:
        LOG.info('configuration_valid')
        return 0
    stopped = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_args: stopped.set())
    run(config, stopped)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
