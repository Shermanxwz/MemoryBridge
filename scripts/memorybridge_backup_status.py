#!/usr/bin/env python3
"""Publish source/capture receipts without making source backup depend on capture."""
from __future__ import annotations

import argparse
import os
import time
from pathlib import Path

from memorybridge.backup_status import (
    DEFAULT_DIR,
    SAFE_JOB,
    now,
    observe_capture,
    publish,
    read_receipt,
)


def wait_spool(root: Path, timeout: int = 150) -> None:
    if not all((root / name).is_dir() for name in ("pending", "transcript-jobs")):
        raise RuntimeError("configured spool is missing; refusing to assume it is drained")
    deadline = time.monotonic() + timeout
    while True:
        if (not any((root / "pending").glob("*.json"))
                and not any((root / "transcript-jobs").glob("*.json"))):
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("spool not drained before snapshot; backup will retry")
        time.sleep(2)


def capture_status(root: Path, directory: Path = DEFAULT_DIR) -> dict:
    """Always permit durable-source backup; separately fail closed on capture.

    This intentionally never deletes, renames, or uploads any pending item or
    transcript reference. It replaces wait-spool only in the backup preflight;
    strict wait-spool remains available for callers that require it.
    """
    observation = observe_capture(root)
    publish("capture", ok=observation["check_passed"], directory=directory,
            evidence={"checks": {"local_queue": observation}})
    if observation["check_passed"] is not True:
        # Old services do not yet list the capture job. Turn their configured
        # source job red immediately, preserving last-good snapshot evidence.
        # A later verified backup succeeds with checks.capture=false attached.
        publish("memorybridge", ok=False, directory=directory,
                evidence={"checks": {"capture": observation}})
    return observation


def mark_if_failed(job: str, directory: Path) -> None:
    if not SAFE_JOB.fullmatch(job):
        raise ValueError("invalid backup job")
    if os.getenv("SERVICE_RESULT") in (None, "success"):
        return
    if (job == "service-assets" and os.getenv("EXIT_CODE") == "exited"
            and os.getenv("EXIT_STATUS") == "79"):
        invocation = os.getenv("INVOCATION_ID")
        try:
            current = read_receipt(directory / f"{job}.json")
            attempt = current.get("attempt_evidence") or {}
            if (invocation and current.get("status") == "failed"
                    and attempt.get("service_invocation_id") == invocation
                    and attempt.get("retry_policy", {}).get("exit_status") == 79
                    and attempt.get("service_upload_gate", {}).get("check_passed") is False):
                return
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        publish(job, ok=False, directory=directory,
                evidence={"service_upload_gate": {"check_passed": False, "state": "approval_required",
                                                 "reason": "service_state_upload_requires_explicit_approval"},
                          "retry_policy": {"exit_status": 79, "automatic_retry_allowed": False,
                                           "state": "explicit_user_approval_required",
                                           "next_attempt": "scheduled_timer_rechecks_gate"},
                          "service_invocation_id": invocation})
        return
    if (job == "memorybridge" and os.getenv("EXIT_CODE") == "exited"
            and os.getenv("EXIT_STATUS") == "78"):
        # ExecStopPost must not erase a detailed failure written by this exact
        # service invocation. An old receipt, or failed receipt write, cannot
        # qualify; publish a generic current scope block in that case.
        invocation = os.getenv("INVOCATION_ID")
        try:
            current = read_receipt(directory / f"{job}.json")
            attempt = current.get("attempt_evidence") or {}
            if (invocation and current.get("status") == "failed"
                    and attempt.get("service_invocation_id") == invocation
                    and attempt.get("retry_policy", {}).get("exit_status") == 78):
                return
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        publish(job, ok=False, directory=directory,
                evidence={"retry_policy": {"exit_status": 78, "automatic_retry_allowed": False,
                                           "state": "scope_requires_review_or_recheck",
                                           "next_attempt": "scheduled_timer_or_manual"},
                          "service_invocation_id": invocation})
        return
    publish(job, ok=False, directory=directory)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["mark-if-failed", "wait-spool",
                                           "capture-status", "publish-summary"])
    parser.add_argument("job", nargs="?")
    args = parser.parse_args()
    directory = Path(os.getenv("MEMORYBRIDGE_BACKUP_STATUS_DIR", str(DEFAULT_DIR)))
    if args.action == "wait-spool":
        wait_spool(Path(os.getenv("MEMORYBRIDGE_BACKUP_SPOOL_DIR", str(Path.home() / ".memorybridge/spool"))))
    elif args.action == "capture-status":
        capture_status(Path(os.getenv("MEMORYBRIDGE_BACKUP_SPOOL_DIR", str(Path.home() / ".memorybridge/spool"))), directory)
    elif args.action == "publish-summary":
        ok = os.getenv("SERVICE_RESULT") == "success"
        publish("summary", ok=ok, directory=directory,
                evidence={"checks": {"daily_summary": {"verified_at": now(), "check_passed": True}}} if ok else None)
    else:
        mark_if_failed(args.job or "memorybridge", directory)


if __name__ == "__main__":
    main()
