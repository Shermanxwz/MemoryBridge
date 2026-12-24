import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('clouddrive_proxy', Path(__file__).resolve().parents[1] / 'scripts' / 'memorybridge_clouddrive_proxy.py')
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)


@pytest.fixture
def config_files(tmp_path):
    tmp_path.chmod(0o700)
    for name in ('id_ed25519', 'known_hosts'):
        (tmp_path / name).write_text('fixture only\n')
        (tmp_path / name).chmod(0o600)
    value = {'container': 'clouddrive', 'relay_host': 'relay.example.test', 'relay_port': 22,
             'relay_user': 'mb-cloud-relay', 'bind_port': 10853,
             'identity_file': str(tmp_path / 'id_ed25519'), 'known_hosts_file': str(tmp_path / 'known_hosts')}
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return path, value


def load_fixture(config_files):
    path, _ = config_files
    return m.load_config(path, owner_uid=os.getuid())


def test_loopback_only_pinned_ssh_command(config_files):
    config = load_fixture(config_files)
    command = m.ssh_command(config, m.Target(100, 1, 200), 9)
    assert command[:5] == ['/usr/bin/nsenter', '--target', '100', '--net=/proc/self/fd/9', '/usr/bin/ssh']
    assert command[command.index('-D') + 1] == '127.0.0.1:10853'
    assert command[-2:] == ['--', 'relay.example.test']
    for expected in ('StrictHostKeyChecking=yes', 'HostKeyAlgorithms=ssh-ed25519', 'IdentitiesOnly=yes',
                     'IdentityAgent=none', 'ServerAliveInterval=15', 'ServerAliveCountMax=2',
                     'ExitOnForwardFailure=yes', 'PasswordAuthentication=no', 'BatchMode=yes',
                     'ProxyCommand=none', 'ProxyJump=none', 'ControlMaster=no'):
        assert expected in command
    assert command[command.index('-F') + 1] == '/dev/null'
    assert '-N' in command and '-T' in command


@pytest.mark.parametrize(('key', 'value'), [
    ('relay_host', '-oProxyCommand=evil'), ('relay_host', 'host\nother'), ('relay_host', 'a..example'),
    ('relay_host', '127.0.0.1'), ('relay_host', '::'), ('relay_user', 'root;command'),
    ('container', '--privileged'), ('bind_port', True), ('relay_port', 65536), ('bind_port', 0),
    ('identity_file', '/tmp/elsewhere'), ('unknown', 'value'),
])
def test_reject_unsafe_config(config_files, key, value):
    path, values = config_files
    values[key] = value
    path.write_text(json.dumps(values))
    with pytest.raises(m.ConfigurationError):
        load_fixture(config_files)


def test_private_key_permissions_and_symlink_are_rejected(config_files):
    path, values = config_files
    identity = Path(values['identity_file'])
    identity.chmod(0o644)
    with pytest.raises(m.ConfigurationError):
        load_fixture(config_files)
    identity.unlink()
    identity.symlink_to(values['known_hosts_file'])
    with pytest.raises(m.ConfigurationError):
        load_fixture(config_files)


def test_mutable_config_directory_is_rejected(config_files):
    path, _ = config_files
    path.parent.chmod(0o777)
    with pytest.raises(m.ConfigurationError):
        load_fixture(config_files)


@pytest.mark.parametrize('value', [None, [], {}, {'Running': True, 'Pid': True},
                                  {'Running': True, 'Pid': 1}, {'Running': True, 'Pid': 3.5}])
def test_docker_state_validation(value):
    if value == {}:
        assert m.parse_container_state(value) is None
    else:
        with pytest.raises(m.NamespaceUnavailable):
            m.parse_container_state(value)


def test_stopped_or_restarting_container_never_gets_a_proxy():
    assert m.parse_container_state({'Running': False, 'Pid': 500}) is None
    assert m.parse_container_state({'Running': True, 'Restarting': True, 'Pid': 500}) is None
    assert m.parse_container_state({'Running': True, 'Pid': 500}) == 500


def test_namespace_pin_rejects_pid_reuse_and_closes_descriptor(monkeypatch):
    closed = []
    monkeypatch.setattr(m.os, 'open', lambda *_: 10)
    monkeypatch.setattr(m.os, 'close', closed.append)
    monkeypatch.setattr(m.os, 'fstat', lambda _: type('Stat', (), {'st_ino': 200})())
    monkeypatch.setattr(m, 'process_target', lambda _: m.Target(50, 999, 200))
    with pytest.raises(m.NamespaceUnavailable):
        m.pin_namespace(m.Target(50, 100, 200))
    assert closed == [10]


def test_namespace_pin_refuses_host_namespace(monkeypatch):
    closed = []
    target = m.Target(50, 100, 200)
    monkeypatch.setattr(m.os, 'open', lambda *_: 10)
    monkeypatch.setattr(m.os, 'close', closed.append)
    monkeypatch.setattr(m.os, 'fstat', lambda _: type('Stat', (), {'st_ino': 200})())
    monkeypatch.setattr(m.os, 'stat', lambda _: type('Stat', (), {'st_ino': 200})())
    monkeypatch.setattr(m, 'process_target', lambda _: target)
    with pytest.raises(m.NamespaceUnavailable):
        m.pin_namespace(target)
    assert closed == [10]


class Child:
    def __init__(self, pid):
        self.pid = pid
        self.code = None
        self.waits = 0

    def poll(self):
        return self.code

    def wait(self, **_kwargs):
        self.waits += 1
        return self.code


def test_container_restart_stops_and_reaps_old_namespace(config_files):
    children, stopped = [], []

    def spawn(_config, target):
        child = Child(len(children) + 100)
        children.append((target, child))
        return child

    def stop(child):
        stopped.append(child)
        child.code = -15
        child.wait()

    supervisor = m.Supervisor(load_fixture(config_files), spawn=spawn, stop=stop)
    old, new = m.Target(1000, 1, 2), m.Target(2000, 3, 4)
    supervisor.reconcile(old, 0)
    supervisor.reconcile(new, 2)
    assert stopped == [children[0][1]]
    assert children[0][1].waits == 1
    assert [item[0] for item in children] == [old, new]
    supervisor.reconcile(None, 4)
    assert stopped == [item[1] for item in children]
    assert supervisor.child is None


def test_failed_spawn_backoff_is_bounded_and_no_hot_loop(config_files):
    attempts = []

    def spawn(*_):
        attempts.append(True)
        raise OSError('sensitive failure detail must never enter logs')

    supervisor = m.Supervisor(load_fixture(config_files), spawn=spawn)
    target = m.Target(100, 1, 2)
    supervisor.reconcile(target, 0)
    assert supervisor.retry_at == 2
    supervisor.reconcile(target, 1)
    assert len(attempts) == 1
    supervisor.reconcile(target, 2)
    assert supervisor.retry_at == 6
    supervisor.reconcile(target, 6)
    assert supervisor.retry_at == 14
    supervisor.failures = 1000
    supervisor.reconcile(target, 10000)
    assert supervisor.retry_at == 10060


def test_unexpected_ssh_exit_is_reaped_before_retry(config_files):
    children = []

    def spawn(*_):
        child = Child(300 + len(children))
        children.append(child)
        return child

    supervisor = m.Supervisor(load_fixture(config_files), spawn=spawn)
    target = m.Target(100, 1, 2)
    supervisor.reconcile(target, 0)
    children[0].code = 255
    supervisor.reconcile(target, 1)
    assert children[0].waits == 1
    assert supervisor.child is None and supervisor.retry_at == 3
    supervisor.reconcile(target, 3)
    assert len(children) == 2


def test_failure_details_are_not_logged(config_files, caplog):
    def spawn(*_):
        raise OSError('TOKEN=secret https://signed.example/secret')

    supervisor = m.Supervisor(load_fixture(config_files), spawn=spawn)
    supervisor.reconcile(m.Target(100, 1, 2), 0)
    assert 'OSError' in caplog.text
    assert 'TOKEN' not in caplog.text and 'signed.example' not in caplog.text


def test_shutdown_during_inspect_cannot_start_a_child(config_files, monkeypatch):
    stopped = threading.Event()
    calls = []

    class FakeSupervisor:
        def __init__(self, _config):
            pass
        def reconcile(self, *args):
            calls.append('reconcile')
        def close(self):
            calls.append('close')

    monkeypatch.setattr(m, 'Supervisor', FakeSupervisor)

    def inspect(_container):
        stopped.set()
        return m.Target(100, 1, 2)

    m.run(load_fixture(config_files), stopped, inspect=inspect)
    assert calls == ['close']


def test_stop_escalates_and_reaps_a_real_stubborn_child():
    child = subprocess.Popen([sys.executable, '-u', '-c',
        'import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print("ready",flush=True); time.sleep(30)'],
        start_new_session=True, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == 'ready'
        start = time.monotonic()
        m.stop_child(child, timeout=0.1)
        assert child.returncode == -signal.SIGKILL
        assert time.monotonic() - start < 2
        with pytest.raises(ProcessLookupError):
            os.kill(child.pid, 0)
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        child.stdout.close()
