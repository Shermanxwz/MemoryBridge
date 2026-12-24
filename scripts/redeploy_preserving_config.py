#!/usr/bin/env python3
"""Operator-only rolling image change preserving auth, mounts and Docker options.

Uses the local Docker API so credentials never enter command-line arguments or
stdout. Keeps stopped originals for rollback; never touches their mounted data.
"""
from __future__ import annotations

import argparse
import copy
import http.client
import json
import re
import socket
import time
from pathlib import Path
from urllib.parse import quote

NAMES = ("memorybridge-chatgpt", "memorybridge-worker", "memorybridge")
BACKUP_JOBS = "memorybridge,service-assets,summary"
WORKER_IMAGE_MANIFEST = Path(__file__).resolve().parents[1] / "deploy" / "worker-image.json"


class DockerConnection(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=40)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/var/run/docker.sock")


def api(method: str, path: str, data=None, *, missing_ok=False):
    client = DockerConnection()
    try:
        client.request(method, path, body=json.dumps(data) if data is not None else None,
                       headers={"Content-Type": "application/json"})
        response = client.getresponse()
        raw = response.read()
        if response.status == 404 and missing_ok:
            return None
        if response.status >= 400:
            raise RuntimeError(f"Docker {method} operation failed: HTTP {response.status}")
        return json.loads(raw) if raw else None
    finally:
        client.close()


def replacement_body(
    profile: dict,
    image: str,
    *,
    search_v2: bool | None = None,
    search_index_dim: str | None = None,
    search_reuse_vector_collections: str | None = None,
    search_min_vector_score: str | None = None,
) -> dict:
    body = copy.deepcopy(profile["Config"])
    body["Image"] = image
    original = list(body.get("Env") or [])
    overridden = ("MEMORYBRIDGE_BACKUP_STATUS_JOBS=",)
    if search_v2 is not None:
        overridden += ("MEMORY_SEARCH_V2=",)
    if search_index_dim is not None:
        overridden += ("MEMORYBRIDGE_SEARCH_INDEX_DIM=",)
    if search_reuse_vector_collections is not None:
        overridden += ("MEMORYBRIDGE_SEARCH_REUSE_VECTOR_COLLECTIONS=",)
    if search_min_vector_score is not None:
        overridden += ("MEMORYBRIDGE_SEARCH_MIN_VECTOR_SCORE=",)
    body["Env"] = [value for value in original if not value.startswith(overridden)]
    body["Env"].append("MEMORYBRIDGE_BACKUP_STATUS_JOBS=" + BACKUP_JOBS)
    if search_v2 is not None:
        body["Env"].append("MEMORY_SEARCH_V2=" + ("true" if search_v2 else "false"))
    if search_index_dim is not None:
        body["Env"].append("MEMORYBRIDGE_SEARCH_INDEX_DIM=" + search_index_dim)
    if search_reuse_vector_collections is not None:
        body["Env"].append("MEMORYBRIDGE_SEARCH_REUSE_VECTOR_COLLECTIONS=" + search_reuse_vector_collections)
    if search_min_vector_score is not None:
        body["Env"].append("MEMORYBRIDGE_SEARCH_MIN_VECTOR_SCORE=" + search_min_vector_score)
    for value in original:
        if not value.startswith(overridden):
            assert value in body["Env"], "existing environment must not change"
    body["Labels"] = {**(body.get("Labels") or {}), "memorybridge.maintenance": "backup-recovery"}
    body["HostConfig"] = copy.deepcopy(profile["HostConfig"])
    return body


def validate_targets(names: tuple[str, ...]) -> tuple[str, ...]:
    if not names or len(set(names)) != len(names) or any(name not in NAMES for name in names):
        raise ValueError("select distinct documented MemoryBridge containers")
    return names


def verify_worker_image_pin(image_info: dict, names: tuple[str, ...]) -> None:
    """Fail before mutation when an ordinary rollout would revert the repaired worker."""
    if "memorybridge-worker" not in names:
        return
    manifest = json.loads(WORKER_IMAGE_MANIFEST.read_text())
    if not isinstance(manifest, dict) or type(manifest.get("schema")) is not int or manifest["schema"] != 1:
        raise ValueError("invalid worker image deployment manifest")
    expected = manifest.get("image_id")
    if manifest.get("container") != "memorybridge-worker" or not isinstance(expected, str):
        raise ValueError("invalid worker image deployment manifest")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", expected):
        raise ValueError("invalid worker image ID pin")
    if image_info.get("Id") != expected:
        raise RuntimeError(
            "worker image does not match deploy/worker-image.json; "
            "review and update the pin before changing the worker, or select API containers explicitly"
        )


def redeploy(
    image: str,
    suffix: str,
    *,
    containers: tuple[str, ...] | None = None,
    search_v2: bool | None = None,
    search_index_dim: str | None = None,
    search_reuse_vector_collections: str | None = None,
    search_min_vector_score: str | None = None,
) -> list[dict]:
    if not suffix.replace("-", "").isalnum():
        raise ValueError("invalid rollback suffix")
    names = validate_targets(NAMES if containers is None else containers)
    image_info = api("GET", "/images/" + quote(image, safe="") + "/json")
    verify_worker_image_pin(image_info, names)
    # Resolve once and use the immutable local ID, not a tag that can move after preflight.
    resolved_image = image_info["Id"]
    profiles = {name: api("GET", "/containers/" + name + "/json") for name in names}
    for name in names:
        if api("GET", "/containers/" + name + "-before-" + suffix + "/json", missing_ok=True):
            raise RuntimeError("rollback name already exists")
        if profiles[name]["HostConfig"]["NetworkMode"] != "host":
            raise RuntimeError("this operator rollout expects the documented host-network deployment")
    changed = []
    try:
        for name in names:
            original = profiles[name]
            row = {"name": name, "old_id": original["Id"], "new_id": None, "renamed": False}
            changed.append(row)
            api("POST", "/containers/" + original["Id"] + "/stop?t=10")
            api("POST", "/containers/" + original["Id"] + "/rename?name=" + name + "-before-" + suffix)
            row["renamed"] = True
            created = api(
                "POST", "/containers/create?name=" + name,
                replacement_body(
                    original,
                    resolved_image,
                    search_v2=search_v2,
                    search_index_dim=search_index_dim,
                    search_reuse_vector_collections=search_reuse_vector_collections,
                    search_min_vector_score=search_min_vector_score,
                ),
            )
            row["new_id"] = created["Id"]
            api("POST", "/containers/" + created["Id"] + "/start")
            for _ in range(20):
                state = api("GET", "/containers/" + created["Id"] + "/json")["State"]
                if not state["Running"]:
                    raise RuntimeError("replacement container stopped unexpectedly")
                if name == "memorybridge-worker":
                    time.sleep(2)
                    break
                port = 18765 if name.endswith("chatgpt") else 8765
                for entry in original.get("Config", {}).get("Env") or ():
                    if entry.startswith("MEMORYBRIDGE_PORT="):
                        try:
                            port = int(entry.split("=", 1)[1].strip())
                        except ValueError:
                            pass
                        break
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                except OSError:
                    time.sleep(1)
            else:
                raise RuntimeError("replacement endpoint not ready")
            print(json.dumps({"replaced": name, "running": True}), flush=True)
    except Exception:
        for row in reversed(changed):
            if row["new_id"]:
                api("DELETE", "/containers/" + row["new_id"] + "?force=true&v=false")
            if row["renamed"]:
                api("POST", "/containers/" + row["old_id"] + "/rename?name=" + row["name"])
            api("POST", "/containers/" + row["old_id"] + "/start")
        raise
    return changed


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--rollback-suffix", required=True)
    parser.add_argument("--container", action="append", choices=NAMES,
                        help="only replace these containers (repeat to select multiple)")
    parser.add_argument("--memory-search-v2", choices=("true", "false"))
    parser.add_argument("--search-index-dim")
    parser.add_argument("--search-reuse-vector-collections")
    parser.add_argument("--search-min-vector-score")
    args = parser.parse_args()
    redeploy(
        args.image,
        args.rollback_suffix,
        containers=None if args.container is None else tuple(args.container),
        search_v2=None if args.memory_search_v2 is None else args.memory_search_v2 == "true",
        search_index_dim=args.search_index_dim,
        search_reuse_vector_collections=args.search_reuse_vector_collections,
        search_min_vector_score=args.search_min_vector_score,
    )
