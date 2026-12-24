import importlib.util
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

spec = importlib.util.spec_from_file_location('retention_budget_backup',
    Path(__file__).resolve().parents[1] / 'scripts/memorybridge_cloud_backup.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def test_retention_timeout_is_applied_inside_container_and_on_docker_client():
    with patch.object(m.time, 'monotonic', return_value=100):
        token = m._RETENTION_DEADLINE.set(150)
        try:
            command = m.cloud_command('sha256sum ./backup.age')
            assert command[5] == m._WATCHDOG_SHELL
            assert command[-1].startswith('timeout -k 5 50 sh -c ')
            result = subprocess.CompletedProcess(command, 0, stdout='ok', stderr='')
            with patch.object(m.subprocess, 'run', return_value=result) as child:
                m.run_command(command, timeout=7200)
            assert child.call_args.kwargs['timeout'] == 65
        finally:
            m._RETENTION_DEADLINE.reset(token)


@pytest.mark.parametrize('supported', [True, False])
def test_timed_job_runs_once_preserves_exit_and_streams(tmp_path, supported):
    # No Docker, mount, or elevated permissions in this test.
    probe = tmp_path / 'unshare'
    probe.write_text('#!/bin/sh\n' + (
        'test "$1" = -pf || exit 12\nshift\nexec "$@"\n' if supported else 'exit 1\n'))
    probe.chmod(0o700)
    invocation = m.cloud_command('unused', inner_timeout=20)[3:]
    invocation[-1] = 'echo attempt >> calls; cat; exit 37'
    result = subprocess.run(invocation, cwd=tmp_path, env=dict(os.environ, PATH=f'{tmp_path}:/usr/bin:/bin'),
                            input=b'quoted "$1"\n', capture_output=True, timeout=5)
    assert result.returncode == 37
    assert result.stdout == b'quoted "$1"\n'
    assert (tmp_path / 'calls').read_text().splitlines() == ['attempt']


def test_inner_deadline_never_extends_retention_budget():
    assert m.cloud_command(':')[-1].startswith('cd ')
    with pytest.raises(ValueError):
        m.cloud_command(':', inner_timeout=0)
    with patch.object(m, 'retention_time_left', return_value=17):
        assert m.cloud_command(':', inner_timeout=300)[-1].startswith('timeout -k 5 17 ')
        assert m.cloud_command(':', inner_timeout=5)[-1].startswith('timeout -k 5 5 ')


def test_expired_budget_cannot_start_another_remote_operation():
    with patch.object(m.time, 'monotonic', return_value=100):
        token = m._RETENTION_DEADLINE.set(99)
        try:
            with patch.object(m.subprocess, 'run') as child:
                with pytest.raises(m.BackupError, match='budget exhausted'):
                    m.run_command(['docker', 'exec', 'fixture', 'true'])
                child.assert_not_called()
        finally:
            m._RETENTION_DEADLINE.reset(token)


def test_deferred_retention_preserves_backup_receipt_and_resets_budget(tmp_path):
    from memorybridge.backup_status import now, publish, read_receipt
    publish('memorybridge', ok=True, directory=tmp_path,
            evidence={'collections': {'raw': {'verified_at': now(), 'checksum_verified': True}}})
    original = read_receipt(tmp_path / 'memorybridge.json')
    with patch.object(m, 'require_cloud_mount'), patch.object(m, 'CLEANUP_VERIFIED', False), \
            patch.object(m, 'PRUNE_REMOTE', True), \
            patch.object(m, 'prune_complete_sets', side_effect=m.BackupError('timeout')):
        report = m.cleanup_completed_set([], [], '/CloudDrive/fixture/sets/current.json')
    assert report['remote_retention'] == 'deferred'
    assert read_receipt(tmp_path / 'memorybridge.json') == original
    assert m._RETENTION_DEADLINE.get() is None
