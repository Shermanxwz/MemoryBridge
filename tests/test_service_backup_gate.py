import builtins
import configparser
import json
from pathlib import Path

import pytest

from memorybridge import service_backup_gate as gate
from memorybridge.backup_status import load_status, now, publish, read_receipt
from scripts import memorybridge_backup_status as status
from scripts import memorybridge_service_backup as service


def record(*, released=False):
    value = {'schema': 1, 'state': 'released' if released else 'held',
             'reason': 'explicit_source_config_upload_approval_recorded' if released
                       else 'source_config_upload_requires_explicit_approval',
             'source_revision': 'a' * 40, 'policy_sha256': 'b' * 64}
    if released:
        value['approval_reference'] = 'Sentinel_explicit_test_approval'
    return value


def write_hold(tmp_path, monkeypatch, value=None):
    path = tmp_path / 'hold.json'
    path.write_text(json.dumps(record() if value is None else value))
    path.chmod(0o600)
    monkeypatch.setattr(gate, 'HOLD_PATH', path)
    return path


def test_held_gate_retains_bounded_actionable_metadata(tmp_path, monkeypatch):
    write_hold(tmp_path, monkeypatch)
    with pytest.raises(gate.ServiceUploadHeld) as exc:
        gate.check_upload_authorization()
    evidence = exc.value.evidence
    assert evidence['retry_policy']['exit_status'] == 79
    assert evidence['retry_policy']['automatic_retry_allowed'] is False
    assert evidence['service_upload_gate']['source_revision'] == 'a' * 40


@pytest.mark.parametrize('fault', ['missing', 'invalid_json', 'unsafe_permissions', 'directory', 'symlink',
                                  'too_large', 'invalid_schema', 'invalid_state', 'invalid_revision',
                                  'invalid_policy', 'invalid_reason', 'released_without_approval'])
def test_missing_malformed_or_unsafe_gate_never_releases(tmp_path, monkeypatch, fault):
    path = write_hold(tmp_path, monkeypatch)
    if fault == 'missing':
        path.unlink()
    elif fault == 'invalid_json':
        path.write_text('not json: must not echo')
    elif fault == 'unsafe_permissions':
        path.chmod(0o644)
    elif fault == 'directory':
        path.unlink()
        path.mkdir()
    elif fault == 'symlink':
        target = tmp_path / 'target.json'
        path.rename(target)
        path.symlink_to(target)
    elif fault == 'too_large':
        path.write_bytes(b' ' * (gate.MAX_HOLD_BYTES + 1))
    else:
        value = record()
        key, replacement = {
            'invalid_schema': ('schema', True), 'invalid_state': ('state', 'approved'),
            'invalid_revision': ('source_revision', 'anything'), 'invalid_policy': ('policy_sha256', 'invalid'),
            'invalid_reason': ('reason', 'secret that must not be echoed'),
            'released_without_approval': ('state', 'released'),
        }[fault]
        value[key] = replacement
        path.write_text(json.dumps(value))
    with pytest.raises(gate.ServiceUploadHeld) as exc:
        gate.check_upload_authorization()
    assert exc.value.evidence['service_upload_gate']['reason'] == 'hold_metadata_missing_invalid_or_unsafe'
    assert 'must not' not in str(exc.value.evidence)


def test_explicit_released_record_preserves_normal_entry_flow(tmp_path, monkeypatch):
    write_hold(tmp_path, monkeypatch, record(released=True))
    gate.check_upload_authorization()

    class ReachedOriginalWorkflow(Exception):
        pass

    def original_private_file(_path):
        raise ReachedOriginalWorkflow

    monkeypatch.setattr(service, 'run', lambda args: ('a' * 40 + '\n').encode())
    monkeypatch.setattr(service, 'configured_policy_snapshot', lambda: (b'policy', {'sha256': 'b' * 64}))
    monkeypatch.setattr(service, 'private_file', original_private_file)
    with pytest.raises(ReachedOriginalWorkflow):
        service.backup()


def test_hold_blocks_before_any_identity_credential_source_or_cloud_access(tmp_path, monkeypatch):
    write_hold(tmp_path, monkeypatch)

    def unexpected(*args, **kwargs):
        pytest.fail('held backup must not access credentials, source packing, or cloud')

    for name in ('private_file', 'run', 'sqlite_snapshot', 'configured_policy_snapshot'):
        monkeypatch.setattr(service, name, unexpected)
    monkeypatch.setattr(service.cloud, 'ensure_remote_dir', unexpected)
    monkeypatch.setattr(service.cloud, 'upload_file', unexpected)
    with pytest.raises(gate.ServiceUploadHeld):
        service.backup()
    with pytest.raises(gate.ServiceUploadHeld):
        service.pack_state(tmp_path)


def test_main_hold_preserves_last_success_but_never_healthy(tmp_path, monkeypatch):
    write_hold(tmp_path, monkeypatch)
    receipt_dir = tmp_path / 'receipts'
    publish('service-assets', ok=True, directory=receipt_dir,
            evidence={'assets': {'verified_at': now(), 'checksum_verified': True, 'snapshot': 'old-full.age'}})
    old = read_receipt(receipt_dir / 'service-assets.json')['last_success']
    monkeypatch.setenv('MEMORYBRIDGE_BACKUP_STATUS_DIR', str(receipt_dir))
    monkeypatch.setenv('INVOCATION_ID', 'test-invocation')
    monkeypatch.setattr(service, 'open', lambda *args: builtins.open(tmp_path / 'test.lock', 'w'), raising=False)
    assert service.main() == 79
    current = read_receipt(receipt_dir / 'service-assets.json')
    assert current['status'] == 'failed' and current['last_success'] == old
    assert current['attempt_evidence']['service_invocation_id'] == 'test-invocation'
    summary = load_status(receipt_dir, ('service-assets',))
    assert summary['healthy'] is False
    assert summary['jobs']['service-assets']['source_backup_healthy'] is False


def test_stop_hook_keeps_exact_current_invocation_detail(tmp_path, monkeypatch):
    write_hold(tmp_path, monkeypatch)
    try:
        gate.check_upload_authorization()
    except gate.ServiceUploadHeld as exc:
        evidence = exc.evidence
    evidence['service_invocation_id'] = 'this-invocation'
    publish('service-assets', ok=False, evidence=evidence, directory=tmp_path)
    previous = (tmp_path / 'service-assets.json').read_bytes()
    for key, value in {'SERVICE_RESULT': 'exit-code', 'EXIT_CODE': 'exited', 'EXIT_STATUS': '79',
                       'INVOCATION_ID': 'this-invocation'}.items():
        monkeypatch.setenv(key, value)
    status.mark_if_failed('service-assets', tmp_path)
    assert (tmp_path / 'service-assets.json').read_bytes() == previous


def test_stop_hook_does_not_treat_stale_detail_as_current(tmp_path, monkeypatch):
    publish('service-assets', ok=False, evidence={'service_invocation_id': 'old'}, directory=tmp_path)
    for key, value in {'SERVICE_RESULT': 'exit-code', 'EXIT_CODE': 'exited', 'EXIT_STATUS': '79',
                       'INVOCATION_ID': 'current'}.items():
        monkeypatch.setenv(key, value)
    status.mark_if_failed('service-assets', tmp_path)
    receipt = read_receipt(tmp_path / 'service-assets.json')
    assert receipt['status'] == 'failed'
    assert receipt['attempt_evidence']['service_invocation_id'] == 'current'
    assert receipt['attempt_evidence']['retry_policy']['automatic_retry_allowed'] is False


def test_service_dropin_only_prevents_hold_retry_without_masking_failure():
    path = Path(__file__).resolve().parents[1] / 'deploy/systemd/memorybridge-service-backup.service.d/approval-hold.conf'
    parser = configparser.ConfigParser()
    parser.optionxform = str
    parser.read(path)
    assert parser.sections() == ['Service']
    assert dict(parser['Service']) == {'RestartPreventExitStatus': '79'}


def test_base_service_template_also_prevents_hold_retry_after_fresh_install():
    path = Path(__file__).resolve().parents[1] / 'deploy/systemd/memorybridge-service-backup.service'
    parser = configparser.ConfigParser()
    parser.optionxform = str
    parser.read(path)
    assert parser['Service']['RestartPreventExitStatus'] == '79'
    assert parser['Service']['Restart'] == 'on-failure'
    assert 'SuccessExitStatus' not in parser['Service']


@pytest.mark.parametrize('actual_revision,actual_policy', [('c' * 40, 'b' * 64), ('a' * 40, 'd' * 64)])
def test_released_record_cannot_authorize_future_source_or_policy(tmp_path, monkeypatch,
                                                               actual_revision, actual_policy):
    write_hold(tmp_path, monkeypatch, record(released=True))
    monkeypatch.setattr(service, 'run', lambda args: (actual_revision + '\n').encode())
    monkeypatch.setattr(service, 'configured_policy_snapshot',
                        lambda: (b'policy', {'sha256': actual_policy}))
    monkeypatch.setattr(service, 'private_file', lambda *args: pytest.fail('no credential access on scope drift'))
    monkeypatch.setattr(service.cloud, 'ensure_remote_dir', lambda *args: pytest.fail('no cloud access on drift'))
    with pytest.raises(gate.ServiceUploadHeld):
        service.backup()


def test_upload_recheck_rejects_changed_approval_even_if_new_head_matches_new_record(tmp_path, monkeypatch):
    approved = record(released=True)
    approved['source_revision'] = 'c' * 40
    write_hold(tmp_path, monkeypatch, approved)
    monkeypatch.setattr(service, 'run', lambda args: ('c' * 40 + '\n').encode())
    monkeypatch.setattr(service, 'configured_policy_snapshot', lambda: (b'policy', {'sha256': 'b' * 64}))
    with pytest.raises(gate.ServiceUploadHeld, match='captured'):
        service.verify_captured_service_scope('a' * 40, 'b' * 64)


def test_matching_scope_can_be_rechecked_without_modifying_sources(tmp_path, monkeypatch):
    write_hold(tmp_path, monkeypatch, record(released=True))
    calls = []

    def read_head(args):
        calls.append(args)
        return ('a' * 40 + '\n').encode()

    monkeypatch.setattr(service, 'run', read_head)
    monkeypatch.setattr(service, 'configured_policy_snapshot', lambda: (b'policy', {'sha256': 'b' * 64}))
    service.verify_captured_service_scope('a' * 40, 'b' * 64)
    assert all(args[-2:] == ['rev-parse', 'HEAD'] for args in calls)


def test_receipt_io_failure_does_not_retry_a_known_hold(tmp_path, monkeypatch):
    write_hold(tmp_path, monkeypatch)
    monkeypatch.setattr(service, 'open', lambda *args: builtins.open(tmp_path / 'test.lock', 'w'), raising=False)
    monkeypatch.setattr(service, 'run', lambda *args: pytest.fail('held job must not read source or credentials'))
    monkeypatch.setattr(service.cloud, 'upload_file', lambda *args: pytest.fail('held job must not upload'))

    def fail_publish(*args, **kwargs):
        raise OSError('simulated receipt write failure')

    monkeypatch.setattr(service, 'publish', fail_publish)
    assert service.main() == 79


def standing_record():
    return {'schema': 1, 'state': 'released', 'scope': gate.STANDING_SCOPE,
            'reason': gate.STANDING_RELEASE_REASON, 'policy_sha256': 'b' * 64,
            'approval_reference': 'Sentinel_standing_test_approval'}


@pytest.mark.parametrize('revision', ['a' * 40, 'c' * 40])
def test_standing_release_accepts_any_committed_revision_with_pinned_policy(tmp_path, monkeypatch, revision):
    write_hold(tmp_path, monkeypatch, standing_record())
    assert gate.check_upload_authorization()['source_revision'] is None
    monkeypatch.setattr(service, 'run', lambda args: (revision + '\n').encode())
    monkeypatch.setattr(service, 'configured_policy_snapshot', lambda: (b'policy', {'sha256': 'b' * 64}))
    assert service.authorized_service_scope()[0] == revision
    service.verify_captured_service_scope(revision, 'b' * 64)


def test_standing_release_still_holds_on_policy_change_or_mid_run_drift(tmp_path, monkeypatch):
    write_hold(tmp_path, monkeypatch, standing_record())
    monkeypatch.setattr(service, 'run', lambda args: ('c' * 40 + '\n').encode())
    monkeypatch.setattr(service, 'configured_policy_snapshot', lambda: (b'policy', {'sha256': 'd' * 64}))
    monkeypatch.setattr(service, 'private_file', lambda *args: pytest.fail('no credential access on policy drift'))
    monkeypatch.setattr(service.cloud, 'ensure_remote_dir', lambda *args: pytest.fail('no cloud access on drift'))
    with pytest.raises(gate.ServiceUploadHeld):
        service.backup()
    monkeypatch.setattr(service, 'configured_policy_snapshot', lambda: (b'policy', {'sha256': 'b' * 64}))
    with pytest.raises(gate.ServiceUploadHeld, match='captured'):
        service.verify_captured_service_scope('a' * 40, 'b' * 64)


@pytest.mark.parametrize('mutation', [
    {'reason': 'explicit_source_config_upload_approval_recorded'},
    {'source_revision': 'a' * 40},
    {'approval_reference': None},
    {'state': 'held', 'reason': 'source_config_upload_requires_explicit_approval'},
    {'scope': 'anything_else'},
])
def test_standing_release_requires_exact_well_formed_record(tmp_path, monkeypatch, mutation):
    value = standing_record()
    for key, replacement in mutation.items():
        if replacement is None:
            value.pop(key)
        else:
            value[key] = replacement
    write_hold(tmp_path, monkeypatch, value)
    with pytest.raises(gate.ServiceUploadHeld) as exc:
        gate.check_upload_authorization()
    assert exc.value.evidence['service_upload_gate']['reason'] == 'hold_metadata_missing_invalid_or_unsafe'
