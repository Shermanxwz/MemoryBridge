#!/usr/bin/env python3
"""Enable only backup-status reporting; preserve every existing credential line."""
from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

SETTING = b"MEMORYBRIDGE_BACKUP_STATUS_JOBS="
VALUE = SETTING + b"memorybridge,service-assets,summary\n"


def configure(path: Path) -> None:
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("environment file must be a regular file")
    before = path.read_bytes()
    original_lines = before.splitlines(keepends=True)
    preserved = b"".join(line for line in original_lines if not line.startswith(SETTING))
    after = preserved + (b"\n" if preserved and not preserved.endswith(b"\n") else b"") + VALUE
    fd, temporary = tempfile.mkstemp(prefix=".memorybridge-status-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            os.fchmod(output.fileno(), stat.S_IMODE(metadata.st_mode))
            os.fchown(output.fileno(), metadata.st_uid, metadata.st_gid)
            output.write(after)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


if __name__ == "__main__":
    for target in ("/etc/memorybridge/server.env", "/etc/memorybridge/chatgpt.env"):
        if Path(target).exists():
            configure(Path(target))
    print("Backup status enabled; existing credential lines preserved")
