"""Fail-closed consent gate for full service-state packing and publication."""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

HOLD_PATH = Path('/etc/memorybridge-backup/service-state-upload-hold.json')
HOLD_EXIT_STATUS = 79
MAX_HOLD_BYTES = 4096


class ServiceUploadHeld(RuntimeError):
    def __init__(self, reason: str, *, revision: str | None = None, policy_sha256: str | None = None):
        super().__init__(reason)
        self.evidence = {
            'service_upload_gate': {'check_passed': False, 'state': 'approval_required', 'reason': reason,
                                    'source_revision': revision, 'policy_sha256': policy_sha256},
            'retry_policy': {'exit_status': HOLD_EXIT_STATUS, 'automatic_retry_allowed': False,
                             'state': 'explicit_user_approval_required',
                             'next_attempt': 'scheduled_timer_rechecks_gate; explicit_approval_required_to_release'},
            'service_invocation_id': os.getenv('INVOCATION_ID'),
        }


STANDING_SCOPE = 'standing_any_committed_revision'
EXACT_RELEASE_REASON = 'explicit_source_config_upload_approval_recorded'
STANDING_RELEASE_REASON = 'explicit_standing_source_config_upload_approval_recorded'


def check_upload_authorization(path: Path | None = None) -> dict[str, str | None]:
    """Missing, malformed or unsafe metadata is a hold, never implicit consent.

    A valid held record always blocks, even after code or policy changes. Only a
    deliberately written released record with an explicit approval reference
    can resume the workflow only after the caller binds it to the actual source commit and validated policy. No timer expires this gate.

    An exact release names one source revision.  A standing release, recorded
    only on the owner's explicit request, covers any committed revision of the
    configured source tree; it still pins the upload-scope policy hash, so a
    policy change holds again.  Returned ``source_revision`` is ``None`` for a
    standing release.
    """
    path = HOLD_PATH if path is None else path
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > MAX_HOLD_BYTES):
                raise ValueError
            data = source.read(MAX_HOLD_BYTES + 1)
        if len(data) > MAX_HOLD_BYTES:
            raise ValueError
        record = json.loads(data)
        if (not isinstance(record, dict) or type(record.get('schema')) is not int or record['schema'] != 1
                or record.get('state') not in ('held', 'released')
                or not isinstance(record.get('policy_sha256'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', record['policy_sha256'])):
            raise ValueError
        standing = record['state'] == 'released' and record.get('scope') == STANDING_SCOPE
        if standing:
            if record.get('source_revision') is not None:
                raise ValueError
        elif ('scope' in record
                or not isinstance(record.get('source_revision'), str)
                or not re.fullmatch(r'[0-9a-f]{40}', record['source_revision'])):
            raise ValueError
        if record['state'] == 'released':
            if (record.get('reason') != (STANDING_RELEASE_REASON if standing else EXACT_RELEASE_REASON)
                    or not isinstance(record.get('approval_reference'), str)
                    or not re.fullmatch(r'[A-Za-z0-9:_-]{1,160}', record['approval_reference'])):
                raise ValueError
            return {'source_revision': None if standing else record['source_revision'],
                    'policy_sha256': record['policy_sha256'],
                    'scope': STANDING_SCOPE if standing else 'exact_revision'}
        if record.get('reason') != 'source_config_upload_requires_explicit_approval':
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError):
        # Never echo file contents or arbitrary user-supplied reason strings.
        raise ServiceUploadHeld('hold_metadata_missing_invalid_or_unsafe') from None
    raise ServiceUploadHeld('source_config_upload_requires_explicit_approval',
                            revision=record['source_revision'], policy_sha256=record['policy_sha256'])
