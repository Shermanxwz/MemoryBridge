from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from memorybridge import spool as spool_module
from memorybridge.config import Settings
from memorybridge.models import MemoryPut
from memorybridge.spool import LocalSpool, materialize_transcript_jobs, spool_transcript


class TranscriptJobFairnessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = Settings(spool_dir=self.root / "spool")
        self.spool = LocalSpool(self.settings.spool_dir)

    def source(self, name="source.jsonl", content="one\ntwo\n"):
        path = self.root / name
        path.write_text(content, encoding="utf-8")
        return path

    def job(self, index, source=None):
        source = source or self.root / f"missing-{index}.jsonl"
        path = self.spool.transcript_jobs / f"{index:06d}.json"
        path.write_text(json.dumps({"agent": "test", "path": str(source), "session_id": "s"}))
        path.chmod(0o600)
        return path

    def queued(self, source):
        return self.spool.queue_transcript(agent="test", path=source, session_id="s")

    def test_missing_jobs_do_not_starve_later_sources_across_instances(self):
        missing = [self.job(i) for i in range(20)]
        before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in missing]
        ready = self.job(99, self.source())
        with patch.object(spool_module, "spool_transcript", return_value=1) as spool:
            self.assertEqual(materialize_transcript_jobs(self.settings, max_jobs=1, max_scan=8), (0, 0))
            self.assertEqual(materialize_transcript_jobs(self.settings, max_jobs=1, max_scan=8), (0, 0))
            self.assertEqual(materialize_transcript_jobs(self.settings, max_jobs=1, max_scan=8), (1, 0))
        self.assertEqual(spool.call_count, 1)
        self.assertFalse(ready.exists())
        self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) for p in missing], before)
        self.assertEqual(stat.S_IMODE((self.spool.root / ".transcript-cursor").stat().st_mode), 0o600)

    def test_round_robin_wraps_and_missing_source_can_return(self):
        jobs = [self.job(i) for i in range(5)]
        self.assertEqual(materialize_transcript_jobs(self.settings, max_scan=3), (0, 0))
        self.assertEqual(json.loads((self.spool.root / ".transcript-cursor").read_text()), jobs[2].name)
        self.assertEqual(materialize_transcript_jobs(self.settings, max_scan=3), (0, 0))
        self.assertEqual(json.loads((self.spool.root / ".transcript-cursor").read_text()), jobs[0].name)
        self.source("missing-2.jsonl")
        self.assertEqual(materialize_transcript_jobs(self.settings, max_scan=3), (1, 0))
        self.assertFalse(jobs[2].exists())
        self.assertEqual(len(self.spool.pending_paths()), 1)

    def test_actual_materializations_have_separate_bound(self):
        for i in range(10):
            self.job(i, self.source(f"source-{i}.jsonl"))
        with patch.object(spool_module, "spool_transcript", return_value=1) as spool:
            self.assertEqual(materialize_transcript_jobs(self.settings, max_jobs=2, max_scan=8), (2, 0))
            self.assertEqual(spool.call_count, 2)
            self.assertEqual(materialize_transcript_jobs(self.settings, max_jobs=2, max_scan=8), (2, 0))
            self.assertEqual(spool.call_count, 4)
        self.assertEqual(len(self.spool.transcript_job_paths()), 6)

    def test_scan_and_attempt_limits_and_invalid_values(self):
        for i in range(4):
            self.job(i).write_text("[]")
        self.assertEqual(materialize_transcript_jobs(self.settings, max_scan=2), (0, 2))
        self.assertEqual(len(self.spool.transcript_job_paths()), 2)
        self.assertEqual(materialize_transcript_jobs(self.settings, max_scan=0), (0, 0))
        self.assertEqual(materialize_transcript_jobs(self.settings, max_jobs=0), (0, 0))
        for name in ("max_jobs", "max_scan"):
            for value in (-1, 1.5, True, "8"):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    materialize_transcript_jobs(self.settings, **{name: value})

    def test_corrupt_cursor_restarts_without_discarding_jobs(self):
        self.job(1)
        ready = self.job(2, self.source())
        (self.spool.root / ".transcript-cursor").write_text("{broken")
        self.assertEqual(materialize_transcript_jobs(self.settings), (1, 0))
        self.assertFalse(ready.exists())
        self.assertEqual(len(self.spool.transcript_job_paths()), 1)

    def test_malformed_and_oversized_references_are_preserved_in_quarantine(self):
        raw_jobs = [b"[]", b"{broken", b'{"path":""}', b'{"path":"a\\u0000b"}', b"\xff", b"x" * 65537]
        for i, raw in enumerate(raw_jobs):
            self.job(i).write_bytes(raw)
        self.assertEqual(materialize_transcript_jobs(self.settings), (0, len(raw_jobs)))
        actual = sorted(p.read_bytes() for p in self.spool.failed.glob("transcript-*.json"))
        self.assertEqual(actual, sorted(raw_jobs))

    def test_transient_source_error_is_retained_and_later_job_runs(self):
        first = self.job(1, self.source("first.jsonl"))
        second = self.job(2, self.source("second.jsonl"))
        with patch.object(spool_module, "spool_transcript", side_effect=[OSError("busy"), 1]):
            self.assertEqual(materialize_transcript_jobs(self.settings, max_jobs=2), (1, 0))
        self.assertTrue(first.exists())
        self.assertFalse(second.exists())

    def test_invalid_metadata_is_quarantined_instead_of_crashing_worker(self):
        for i, (field, value) in enumerate((("agent", {}), ("session_id", 3), ("source_device", "x" * 161))):
            path = self.job(i, self.source(f"source-{i}.jsonl"))
            job = json.loads(path.read_text())
            job[field] = value
            path.write_text(json.dumps(job))
        ready = self.job(99, self.source())
        self.assertEqual(materialize_transcript_jobs(self.settings), (1, 3))
        self.assertFalse(ready.exists())
        self.assertEqual(len(self.spool.pending_paths()), 1)

    def test_maximum_valid_metadata_uses_bounded_key_and_retry_is_idempotent(self):
        source = self.source("x" * 240 + ".jsonl")
        first = self.job(1, source)
        job = json.loads(first.read_text())
        job.update(agent="a" * 80, session_id="s" * 256, source_device="d" * 160)
        first.write_text(json.dumps(job))
        second = self.job(2, self.source("second.jsonl"))
        self.assertEqual(materialize_transcript_jobs(self.settings), (2, 0))
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        records = [json.loads(path.read_text()) for path in self.spool.pending_paths()]
        self.assertTrue(all(len(record["idempotency_key"]) <= 512 for record in records))
        long_record = next(record for record in records if record["source_agent"] == job["agent"])
        digest = hashlib.sha256(b"one\ntwo\n").hexdigest()
        legacy = f"transcript:{job['agent']}:{job['session_id']}:{source.name}:0:{digest}"
        self.assertGreater(len(legacy), 512)
        self.assertEqual(
            long_record["idempotency_key"], "transcript:sha256:" + hashlib.sha256(legacy.encode()).hexdigest()
        )
        first.write_text(json.dumps(job))
        self.assertEqual(materialize_transcript_jobs(self.settings), (1, 0))
        self.assertEqual(len(self.spool.pending_paths()), 2)

    def test_expected_validation_failure_retains_reference_and_later_job_runs(self):
        first = self.job(1, self.source("first.jsonl"))
        before = first.read_bytes()
        second = self.job(2, self.source("second.jsonl"))
        try:
            MemoryPut(content="")
        except ValidationError as error:
            validation_error = error
        with patch.object(spool_module, "spool_transcript", side_effect=[validation_error, 1]):
            self.assertEqual(materialize_transcript_jobs(self.settings), (1, 0))
        self.assertEqual(first.read_bytes(), before)
        self.assertFalse(second.exists())

    def test_invalid_unicode_metadata_is_retained_and_later_job_runs(self):
        first = self.job(1, self.source("first.jsonl"))
        job = json.loads(first.read_text())
        job["agent"] = "a\ud800"
        first.write_text(json.dumps(job))
        before = first.read_bytes()
        second = self.job(2, self.source("second.jsonl"))
        self.assertEqual(materialize_transcript_jobs(self.settings), (1, 0))
        self.assertEqual(first.read_bytes(), before)
        self.assertFalse(second.exists())
        self.assertEqual(len(self.spool.pending_paths()), 1)

    def test_retryable_serialization_failures_do_not_leak_private_temporaries(self):
        first = self.job(1, self.source("first.jsonl"))
        job = json.loads(first.read_text())
        job["source_device"] = "\ud800"
        first.write_text(json.dumps(job))
        before = first.read_bytes()
        second = self.job(2, self.source("second.jsonl"))
        self.assertEqual(materialize_transcript_jobs(self.settings), (1, 0))
        self.assertFalse(second.exists())
        for _ in range(3):
            self.assertEqual(materialize_transcript_jobs(self.settings), (0, 0))
            self.assertEqual(first.read_bytes(), before)
            self.assertEqual(list(self.spool.pending.glob("*.tmp")), [])
        self.assertEqual(len(self.spool.pending_paths()), 1)

    def test_failed_put_removes_only_its_own_uncommitted_temp(self):
        existing = self.spool.put(MemoryPut(content="existing", idempotency_key="existing"))
        historical = self.spool.pending / ".historical.tmp"
        historical.write_bytes(b"preserve historical data")
        with patch.object(json, "dump", side_effect=OSError("write failed")):
            with self.assertRaisesRegex(OSError, "write failed"):
                self.spool.put(MemoryPut(content="new", idempotency_key="new"))
        self.assertTrue(existing.exists())
        self.assertEqual(list(self.spool.pending.glob("*.tmp")), [historical])
        self.assertEqual(historical.read_bytes(), b"preserve historical data")

    def test_unknown_exception_surfaces_without_losing_reference_or_cursor_progress(self):
        first = self.job(1, self.source("first.jsonl"))
        second = self.job(2, self.source("second.jsonl"))
        with patch.object(spool_module, "spool_transcript", side_effect=RuntimeError("unexpected")):
            with self.assertRaisesRegex(RuntimeError, "unexpected"):
                materialize_transcript_jobs(self.settings)
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())
        self.assertEqual(materialize_transcript_jobs(self.settings, max_jobs=1), (1, 0))
        self.assertTrue(first.exists())
        self.assertFalse(second.exists())

    def test_failed_sources_also_obey_attempt_limit(self):
        for i in range(5):
            self.job(i, self.source(f"source-{i}.jsonl"))
        with patch.object(spool_module, "spool_transcript", side_effect=OSError("busy")) as spool:
            self.assertEqual(materialize_transcript_jobs(self.settings, max_jobs=2), (0, 0))
        self.assertEqual(spool.call_count, 2)
        self.assertEqual(len(self.spool.transcript_job_paths()), 5)

    def test_transient_reference_error_does_not_block_next_job(self):
        first = self.job(1, self.source("first.jsonl"))
        second = self.job(2, self.source("second.jsonl"))
        real_open = Path.open

        def fail_one(path, *args, **kwargs):
            if path == first and args and args[0] == "rb":
                raise PermissionError("temporary")
            return real_open(path, *args, **kwargs)

        with patch.object(Path, "open", fail_one):
            self.assertEqual(materialize_transcript_jobs(self.settings), (1, 0))
        self.assertTrue(first.exists())
        self.assertFalse(second.exists())

    def test_concurrent_refresh_is_not_deleted_and_retry_is_idempotent(self):
        source = self.source()
        job = self.queued(source)
        real_spool = spool_module.spool_transcript

        def spool_and_refresh(*args, **kwargs):
            count = real_spool(*args, **kwargs)
            self.queued(source)
            return count

        with patch.object(spool_module, "spool_transcript", spool_and_refresh):
            self.assertEqual(materialize_transcript_jobs(self.settings), (0, 0))
        self.assertTrue(job.exists())
        pending = self.spool.pending_paths()
        self.assertEqual(len(pending), 1)
        self.spool.mark_sent(pending[0])
        self.assertEqual(materialize_transcript_jobs(self.settings), (1, 0))
        self.assertFalse(job.exists())
        self.assertEqual(self.spool.pending_paths(), [])
        self.assertEqual(len(list(self.spool.sent.glob("*.json"))), 1)

    def test_refreshed_malformed_reference_is_not_quarantined(self):
        source = self.source()
        job = self.queued(source)
        job.write_text("{broken")
        real_loads = json.loads

        def refresh_before_error(raw, *args, **kwargs):
            if raw == b"{broken":
                self.queued(source)
            return real_loads(raw, *args, **kwargs)

        with patch.object(json, "loads", refresh_before_error):
            self.assertEqual(materialize_transcript_jobs(self.settings), (0, 0))
        self.assertTrue(job.exists())
        self.assertEqual(list(self.spool.failed.glob("*.json")), [])
        self.assertEqual(materialize_transcript_jobs(self.settings), (1, 0))

    def test_source_append_during_materialization_keeps_job(self):
        source = self.source()
        job = self.queued(source)

        def append(*args, **kwargs):
            with source.open("a") as fh:
                fh.write("three\n")
            return 1

        with patch.object(spool_module, "spool_transcript", append):
            self.assertEqual(materialize_transcript_jobs(self.settings), (0, 0))
        self.assertTrue(job.exists())
        self.assertEqual(materialize_transcript_jobs(self.settings), (1, 0))

    def test_source_replacement_with_same_size_and_mtime_keeps_job(self):
        source = self.source(content="old\n")
        job = self.queued(source)
        before = source.stat()

        def replace(*args, **kwargs):
            replacement = self.source("replacement.jsonl", "new\n")
            os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
            os.replace(replacement, source)
            return 1

        with patch.object(spool_module, "spool_transcript", replace):
            self.assertEqual(materialize_transcript_jobs(self.settings), (0, 0))
        self.assertTrue(job.exists())

    def test_in_place_edit_with_restored_mtime_keeps_job(self):
        source = self.source(content="old\n")
        job = self.queued(source)
        before = source.stat()

        def edit(*args, **kwargs):
            source.write_text("new\n")
            # On tmpfs both writes can land in one timestamp tick. Restore mtime
            # until ctime changes, so this exercises the intended version check.
            for _ in range(100):
                os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
                if source.stat().st_ctime_ns != before.st_ctime_ns:
                    break
                time.sleep(0.002)
            self.assertNotEqual(source.stat().st_ctime_ns, before.st_ctime_ns)
            self.assertEqual(source.stat().st_mtime_ns, before.st_mtime_ns)
            return 1

        with patch.object(spool_module, "spool_transcript", edit):
            self.assertEqual(materialize_transcript_jobs(self.settings), (0, 0))
        self.assertTrue(job.exists())

    def test_mutation_while_descriptor_is_read_is_not_spooled(self):
        source = self.source()
        job = self.queued(source)
        real_open = Path.open

        class MutatingReader:
            def __init__(self, fh):
                self.fh = fh

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.fh.close()

            def fileno(self):
                return self.fh.fileno()

            def read(self, size):
                data = self.fh.read(size)
                with real_open(source, "a") as writer:
                    writer.write("three\n")
                return data

        def mutating_open(path, *args, **kwargs):
            fh = real_open(path, *args, **kwargs)
            if path == source and args and args[0] == "rb":
                return MutatingReader(fh)
            return fh

        with patch.object(Path, "open", mutating_open):
            with self.assertRaises(OSError) as raised:
                spool_transcript(self.settings, agent="test", path=source, session_id="s")
        self.assertEqual(raised.exception.errno, errno.EAGAIN)
        self.assertTrue(job.exists())
        self.assertEqual(self.spool.pending_paths(), [])

    def test_oversized_source_is_retained_without_blocking_next_source(self):
        source = self.root / "oversized.jsonl"
        with source.open("wb") as fh:
            fh.truncate(128 * 1024 * 1024 + 1)
        oversized = self.job(1, source)
        ready = self.job(2, self.source())
        self.assertEqual(materialize_transcript_jobs(self.settings), (1, 0))
        self.assertTrue(oversized.exists())
        self.assertFalse(ready.exists())
        self.assertEqual(len(self.spool.pending_paths()), 1)

    def test_source_limit_is_in_bytes_and_oversized_input_is_not_read(self):
        source = self.source(content="é\n")
        with self.assertRaises(OSError) as raised:
            spool_transcript(self.settings, agent="test", path=source, session_id="s", max_source_bytes=2)
        self.assertEqual(raised.exception.errno, errno.EFBIG)
        self.assertEqual(self.spool.pending_paths(), [])
        self.assertEqual(
            spool_transcript(self.settings, agent="test", path=source, session_id="s", max_source_bytes=3), 1
        )

    def test_newline_normalization_and_idempotency_are_backwards_compatible(self):
        source = self.root / "source.jsonl"
        source.write_bytes(b"one\r\ntwo\rthree\n")
        self.assertEqual(spool_transcript(self.settings, agent="test", path=source, session_id="s"), 1)
        record = json.loads(self.spool.pending_paths()[0].read_text())
        expected = "one\ntwo\nthree\n"
        digest = hashlib.sha256(expected.encode()).hexdigest()
        self.assertEqual(record["content"], expected)
        self.assertEqual(record["idempotency_key"], f"transcript:test:s:source.jsonl:0:{digest}")

    def test_listing_tolerates_concurrent_deletion(self):
        for directory, listing in (
            (self.spool.pending, self.spool.pending_paths),
            (self.spool.transcript_jobs, self.spool.transcript_job_paths),
            (self.spool.sent, lambda: spool_module._ordered_json_paths(self.spool.sent, reverse=True)),
        ):
            with self.subTest(directory=directory.name):
                gone = directory / "gone.json"
                gone.write_text("{}")
                retained = directory / "retained.json"
                retained.write_text("{}")
                real_stat = Path.stat

                def delete_before_stat(path, *args, **kwargs):
                    if path == gone:
                        gone.unlink(missing_ok=True)
                    return real_stat(path, *args, **kwargs)

                with patch.object(Path, "stat", delete_before_stat):
                    self.assertEqual(listing(), [retained])

    def test_only_one_materializer_runs_and_producer_is_not_blocked(self):
        source = self.source()
        job = self.queued(source)
        entered, release = threading.Event(), threading.Event()

        def slow_spool(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test release timed out")
            return 1

        with patch.object(spool_module, "spool_transcript", slow_spool), ThreadPoolExecutor(1) as pool:
            worker = pool.submit(materialize_transcript_jobs, self.settings)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(materialize_transcript_jobs(self.settings), (0, 0))
                self.queued(source)
            finally:
                release.set()
            self.assertEqual(worker.result(timeout=5), (0, 0))
        self.assertTrue(job.exists())

    def test_same_process_producers_use_unique_temporary_files(self):
        source = self.source()
        barrier = threading.Barrier(2)
        real_dump = json.dump

        def synchronize(payload, *args, **kwargs):
            barrier.wait(timeout=5)
            return real_dump(payload, *args, **kwargs)

        with patch.object(json, "dump", synchronize), ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.queued, source) for _ in range(2)]
            paths = [future.result(timeout=5) for future in futures]
        self.assertEqual(paths[0], paths[1])
        self.assertEqual(json.loads(paths[0].read_text())["path"], str(source))
        self.assertEqual(list(self.spool.transcript_jobs.glob("*.tmp")), [])

    def test_refresh_during_finalization_waits_and_survives_unlink(self):
        source = self.source()
        job = self.queued(source)
        finishing, producer_started = threading.Event(), threading.Event()
        real_finish = LocalSpool.finish_transcript_job

        def delayed_finish(spool, path):
            finishing.set()
            if not producer_started.wait(5):
                raise RuntimeError("producer did not start")
            real_finish(spool, path)

        def producer():
            if not finishing.wait(5):
                raise RuntimeError("consumer did not finish")
            producer_started.set()
            return self.queued(source)

        with patch.object(LocalSpool, "finish_transcript_job", delayed_finish), ThreadPoolExecutor(2) as pool:
            writer = pool.submit(producer)
            consumer = pool.submit(materialize_transcript_jobs, self.settings)
            self.assertEqual(consumer.result(timeout=5), (1, 0))
            self.assertEqual(writer.result(timeout=5), job)
        self.assertTrue(job.exists())

    def test_job_generation_is_not_changed_by_reinitializing_spool(self):
        job = self.queued(self.source())
        version = spool_module._file_version(job.stat())
        LocalSpool(self.settings.spool_dir)
        self.assertEqual(spool_module._file_version(job.stat()), version)


if __name__ == "__main__":
    unittest.main()
