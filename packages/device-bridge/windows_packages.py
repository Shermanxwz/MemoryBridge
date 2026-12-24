"""Cache the pinned public Microsoft package for authenticated device downloads."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from urllib.request import urlopen


MANIFEST = Path(__file__).resolve().parent / "windows" / "openssh-runtime.json"


def cached_package(state: Path) -> bytes:
    metadata = json.loads(MANIFEST.read_text())
    size, digest = metadata["Size"], metadata["Sha256"]
    directory = Path(state) / "package-cache"
    if directory.is_symlink():
        raise ValueError("Refusing a symlinked package cache")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    destination = directory / f"openssh-{digest}.zip"
    if destination.is_symlink():
        raise ValueError("Refusing a symlinked cached package")
    if destination.is_file() and destination.stat().st_size == size:
        data = destination.read_bytes()
        if hashlib.sha256(data).hexdigest() == digest:
            return data
    descriptor, temporary = tempfile.mkstemp(prefix="openssh-", dir=directory)
    try:
        hasher, received = hashlib.sha256(), 0
        deadline = time.monotonic() + 120
        with os.fdopen(descriptor, "wb") as output, urlopen(metadata["DownloadUrl"], timeout=30) as response:
            if not response.geturl().startswith("https://"):
                raise ValueError("Package download redirected outside HTTPS")
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                received += len(chunk)
                if received > size or time.monotonic() > deadline:
                    raise ValueError("Package download exceeded its expected size or deadline")
                hasher.update(chunk)
                output.write(chunk)
        if received != size or hasher.hexdigest() != digest:
            raise ValueError("Microsoft package failed SHA-256 verification")
        os.replace(temporary, destination)
        return destination.read_bytes()
    finally:
        Path(temporary).unlink(missing_ok=True)
