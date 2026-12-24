from __future__ import annotations

import ast
import hashlib
import io
import json
import subprocess
import tempfile
import types
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from memorybridge import snapshot_scope as scope


class SnapshotScopeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.snapshot = self.root / "source.snapshot"
        self.snapshot.write_bytes(b"local-test-snapshot")
        self.policy = self.root / "policy.json"
        self.policy.write_text(json.dumps({"schema": 1, "collection": "memorybridge_raw",
                                          "allowed_transcript_points": {}}))
        self.policy_sha = hashlib.sha256(self.policy.read_bytes()).hexdigest()
        self.calls = []
        self.container = "a" * 64
        self.observation = {"check_passed": True, "source_count": 1}
        self.fail = None
        self.mutate = False

    def command(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if args[0] == "/usr/bin/nsenter":
            if self.mutate:
                self.snapshot.write_bytes(b"changed")
            return subprocess.CompletedProcess(args, 0, json.dumps(self.observation), "")
        if args[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(args, 0, scope.QDRANT_IMAGE, "")
        if args[1] == self.fail:
            raise scope.SnapshotScopeError("simulated_failure")
        if args[1] == "create":
            return subprocess.CompletedProcess(args, 0, self.container, "")
        if args[1] == "inspect":
            name = args[2]
            data = [{"Id": self.container, "Image": scope.QDRANT_IMAGE,
                     "Config": {"Labels": {"memorybridge.snapshot-scope": name}}}]
            return subprocess.CompletedProcess(args, 0, json.dumps(data), "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def verify(self):
        with patch.object(scope, "_run", self.command), \
             patch.object(scope, "_pin_namespace", return_value=17), \
             patch.object(scope.os, "close", side_effect=lambda fd: None if fd == 17 else ORIGINAL_CLOSE(fd)), \
             patch.object(scope.shutil, "which", side_effect=lambda name: "/usr/bin/" + name), \
             patch.object(scope.shutil, "disk_usage", return_value=types.SimpleNamespace(free=100 * 1024**3)):
            return scope.verify_snapshot_scope(self.snapshot, "memorybridge_raw", self.policy,
                                               self.policy_sha, self.root / "evidence")

    def test_success_binds_hashes_and_isolation(self):
        result = self.verify()
        self.assertIs(result["ok"], True)
        self.assertEqual(result["snapshot_sha256"], hashlib.sha256(self.snapshot.read_bytes()).hexdigest())
        self.assertEqual(result["policy_sha256"], self.policy_sha)
        self.assertTrue(result["temporary_container_removed"])
        self.assertTrue(result["successful_disposable_storage_removed"])
        self.assertFalse((Path(result["evidence_dir"]) / "storage").exists())
        self.assertTrue(self.snapshot.exists())
        create = next(a for a, _ in self.calls if a[1] == "create")
        for value in ["--pull=never", "--network", "none", "--memory", "384m", "--cpus", "1", "--disable-telemetry"]:
            self.assertIn(value, create)
        self.assertFalse(any(x in create for x in ["-p", "--publish", "--force", "--privileged"]))
        self.assertTrue(any("/input/source.snapshot,readonly" in x for x in create))
        nsenter, options = next((a, k) for a, k in self.calls if a[0] == "/usr/bin/nsenter")
        self.assertIn("--net=/proc/self/fd/17", nsenter)
        self.assertIn("-I", nsenter)
        self.assertEqual(set(options["env"]), {"PATH", "HOME", "PYTHONDONTWRITEBYTECODE"})
        self.assertEqual(options["pass_fds"], (17,))
        self.assertEqual(options["timeout"], scope.CHECK_SECONDS)

    def test_false_or_nonliteral_approval_blocks_and_cleans(self):
        for value in [False, "true", 1, None]:
            with self.subTest(value=value):
                self.observation = {"check_passed": value}
                with self.assertRaisesRegex(scope.SnapshotScopeError, "not_authorized"):
                    self.verify()
        self.assertTrue(any(a[1] == "rm" for a, _ in self.calls))
        self.assertTrue(list((self.root / "evidence").glob("*/storage")))

    def test_mutated_snapshot_blocks(self):
        self.mutate = True
        with self.assertRaisesRegex(scope.SnapshotScopeError, "snapshot_changed"):
            self.verify()
        self.assertTrue(self.snapshot.exists())

    def test_uncertain_create_reconciles_owned_container_without_retry(self):
        self.fail = "create"
        with self.assertRaisesRegex(scope.SnapshotScopeError, "simulated_failure"):
            self.verify()
        self.assertEqual(sum(a[1] == "create" for a, _ in self.calls), 1)
        self.assertTrue(any(a[1] == "rm" and a[-1] == self.container for a, _ in self.calls))

    def test_cleanup_failure_prevents_success(self):
        self.fail = "rm"
        with self.assertRaisesRegex(scope.SnapshotScopeError, "cleanup_failed"):
            self.verify()
        receipt = next((self.root / "evidence").glob("*/result.json"))
        self.assertIs(json.loads(receipt.read_text())["ok"], False)

    def test_policy_change_fails_before_docker(self):
        self.policy.write_text("{}")
        with self.assertRaises(Exception):
            self.verify()
        self.assertEqual(self.calls, [])

    def test_disk_admission_fails_without_container(self):
        with patch.object(scope, "_run", self.command), \
             patch.object(scope.shutil, "which", side_effect=lambda name: "/usr/bin/" + name), \
             patch.object(scope.shutil, "disk_usage", return_value=types.SimpleNamespace(free=0)):
            with self.assertRaisesRegex(scope.SnapshotScopeError, "insufficient_local_disk"):
                scope.verify_snapshot_scope(self.snapshot, "memorybridge_raw", self.policy,
                                            self.policy_sha, self.root / "evidence")
        self.assertFalse(any(a[1] == "create" for a, _ in self.calls))

    def test_reject_wrong_collection_and_symlink(self):
        with self.assertRaisesRegex(scope.SnapshotScopeError, "collection_mismatch"):
            scope.verify_snapshot_scope(self.snapshot, "production", self.policy, self.policy_sha, self.root)
        alias = self.root / "alias.snapshot"
        alias.symlink_to(self.snapshot)
        with self.assertRaisesRegex(scope.SnapshotScopeError, "symlinks_forbidden"):
            scope.verify_snapshot_scope(alias, "memorybridge_raw", self.policy, self.policy_sha, self.root)

    def test_empty_or_oversized_snapshot_rejected(self):
        self.snapshot.write_bytes(b"")
        with self.assertRaises(scope.SnapshotScopeError):
            scope._snapshot_hash(self.snapshot)
        self.snapshot.write_bytes(b"ab")
        with patch.object(scope, "MAX_SNAPSHOT_BYTES", 1):
            with self.assertRaises(scope.SnapshotScopeError):
                scope._snapshot_hash(self.snapshot)

    def test_storage_cleanup_rejects_symlink_and_preserves_target(self):
        work = self.root / "work"
        work.mkdir()
        storage = work / "storage"
        storage.mkdir()
        original, parent = storage.stat(), work.stat()
        storage.rmdir()
        target = self.root / "preserved"
        target.mkdir()
        (target / "keep").write_text("fixture")
        storage.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(scope.SnapshotScopeError, "storage_identity_changed"):
            scope._remove_success_storage(work, original, parent)
        self.assertTrue((target / "keep").is_file())


class SnapshotContentAdapterTests(unittest.TestCase):
    def adapter(self, points=None, raw=None):
        tree = ast.parse(scope._CHECKER)
        function = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "qdrant_json")
        self.requests = []
        if raw is None:
            raw = json.dumps({"result": {"points": points or [], "next_page_offset": None}}).encode()
        def open_response(request, timeout):
            self.requests.append(request)
            self.assertEqual(timeout, 5)
            return io.BytesIO(raw)
        namespace = {"json": json, "hashlib": hashlib, "urllib": urllib,
                     "opener": types.SimpleNamespace(open=open_response)}
        exec(compile(ast.Module(body=[function], type_ignores=[]), "checker", "exec"), namespace)  # noqa: S102
        return namespace["qdrant_json"]

    def test_content_is_requested_recomputed_and_stripped(self):
        content = "non-sensitive fixture \ud800"
        point = {"payload": {"content": content, "content_hash": hashlib.sha256(
            content.encode("utf-8", errors="replace")).hexdigest()}}
        adapter = self.adapter([point])
        body = {"with_payload": {"include": ["role", "content_hash"]}}
        result = adapter("POST", "/collections/memorybridge_raw/points/scroll", body)
        self.assertNotIn("content", result["result"]["points"][0]["payload"])
        self.assertIn("content", json.loads(self.requests[0].data)["with_payload"]["include"])
        self.assertNotIn("content", body["with_payload"]["include"])

    def test_forged_metadata_or_missing_content_fails(self):
        for payload in [{"content": "different", "content_hash": "a" * 64},
                        {"content_hash": "a" * 64}]:
            with self.subTest(payload=payload):
                adapter = self.adapter([{"payload": payload}])
                with self.assertRaisesRegex(RuntimeError, "raw_content_hash_mismatch"):
                    adapter("POST", "/collections/memorybridge_raw/points/scroll", {})

    def test_response_limit_fails_closed(self):
        adapter = self.adapter(raw=b" " * (32 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(RuntimeError, "response_too_large"):
            adapter("POST", "/collections/memorybridge_raw/points/scroll", {})

    def test_embedded_checker_uses_no_proxy_and_loopback_only(self):
        self.assertIn("ProxyHandler({})", scope._CHECKER)
        self.assertIn("!= {'lo'}", scope._CHECKER)
        self.assertIn("resource.RLIMIT_AS,(128*1024*1024", scope._CHECKER)
        self.assertNotIn("assert ", scope._CHECKER)


ORIGINAL_CLOSE = scope.os.close


if __name__ == "__main__":
    unittest.main()
