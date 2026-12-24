import copy
import hashlib
import importlib.util
import pathlib
import unittest
import uuid
from unittest.mock import patch

path = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "verify_live_index_acceptance.py"
spec = importlib.util.spec_from_file_location("acceptance", path)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def fixtures(text="  Complete text  ", tagged=True):
    pid = "11111111-2222-4333-8444-aaaaaaaaaaaa"
    payload = {"content": text, "index_status": "indexed"}
    if tagged:
        payload["embedding_input"] = audit.projection_metadata(text)
    unified = {
        "source_collection": audit.RAW,
        "source_id": pid,
        "content": text.strip(),
        "content_hash": hashlib.sha256(text.strip().encode()).hexdigest(),
    }
    if tagged:
        unified["embedding_input"] = payload["embedding_input"]
    uid = str(uuid.uuid5(audit.NAMESPACE, audit.RAW + "\x1f" + pid))
    return {
        audit.RAW: [{"id": pid, "payload": payload}],
        audit.FALLBACK: [{"id": pid, "payload": copy.deepcopy(payload)}],
        audit.UNIFIED: [{"id": uid, "payload": unified}],
        audit.META: [],
    }


def fake_request(data):
    def request(collection, action, body):
        if action == "count":
            return {"count": len(data[collection])}
        assert action == "scroll"
        return {"points": copy.deepcopy(data[collection]), "next_page_offset": None}

    return request


class AcceptanceTests(unittest.TestCase):
    def check(self, data):
        with patch.object(audit, "request", side_effect=fake_request(data)):
            return audit.audit()

    def test_full_input_and_outer_whitespace_parity(self):
        r = self.check(fixtures())
        self.assertTrue(r["acceptance_passed"])
        self.assertEqual(
            r["passes"][0]["collections"][audit.RAW]["semantic_input_coverage"]["full_text_input"], 1
        )

    def test_sampled_unicode_projection_bounded(self):
        text = "文😀" * 5000
        r = self.check(fixtures(text))
        self.assertTrue(r["acceptance_passed"])
        self.assertLessEqual(audit.projection_metadata(text)["input_bytes"], 2048)
        self.assertEqual(
            r["passes"][0]["collections"][audit.RAW]["semantic_input_coverage"]["sampled_input"], 1
        )

    def test_legacy_not_claimed_full_semantic_coverage(self):
        r = self.check(fixtures(tagged=False))
        self.assertTrue(r["acceptance_passed"])
        self.assertEqual(
            r["passes"][0]["collections"][audit.RAW]["semantic_input_coverage"]["legacy_unknown"], 1
        )

    def test_pending_fails_even_if_derived_exists(self):
        data = fixtures()
        data[audit.RAW][0]["payload"]["index_status"] = "pending"
        result = self.check(data)
        self.assertFalse(result["acceptance_passed"])
        coverage = result["passes"][0]["collections"][audit.RAW]["semantic_input_coverage"]
        self.assertEqual(coverage["not_indexed"], 1)
        self.assertEqual(coverage["legacy_unknown"], 0)

    def test_fallback_missing_or_changed_content_fails(self):
        for variant in ["missing", "changed"]:
            data = fixtures()
            if variant == "missing":
                data[audit.FALLBACK] = []
            else:
                data[audit.FALLBACK][0]["payload"]["content"] = "wrong"
            self.assertFalse(self.check(data)["acceptance_passed"])

    def test_unified_identity_hash_and_content_fail_closed(self):
        for field, value in [("source_id", "wrong"), ("content_hash", "wrong"), ("content", "wrong")]:
            data = fixtures()
            data[audit.UNIFIED][0]["payload"][field] = value
            self.assertFalse(self.check(data)["acceptance_passed"])

    def test_unified_orphan_fails(self):
        data = fixtures()
        extra = copy.deepcopy(data[audit.UNIFIED][0])
        extra["id"] = str(uuid.uuid4())
        data[audit.UNIFIED].append(extra)
        self.assertFalse(self.check(data)["acceptance_passed"])

    def test_projection_metadata_recomputed_not_trusted(self):
        data = fixtures("x" * 10000)
        for collection in [audit.RAW, audit.FALLBACK, audit.UNIFIED]:
            data[collection][0]["payload"]["embedding_input"]["source_sha256"] = "forged"
        self.assertFalse(self.check(data)["acceptance_passed"])

    def test_any_index_failure_is_terminal_blocker(self):
        data = fixtures()
        data[audit.META] = [
            {"id": "failure", "payload": {"kind": "search_index_failure", "error_kind": "timeout"}}
        ]
        self.assertFalse(self.check(data)["acceptance_passed"])

    def test_two_pass_mutation_detected(self):
        data = fixtures()
        base = fake_request(data)
        calls = 0

        def changing(collection, action, body):
            nonlocal calls
            if collection == audit.RAW and action == "scroll":
                calls += 1
                if calls == 2:
                    data[audit.RAW][0]["payload"]["new_metadata"] = True
            return base(collection, action, body)

        with patch.object(audit, "request", side_effect=changing):
            result = audit.audit()
        self.assertFalse(result["acceptance_passed"])
        self.assertFalse(result["two_pass_payload_sets_stable"])

    def test_duplicate_ids_and_loop_fail_closed(self):
        with patch.object(
            audit, "request", return_value={"points": [{"id": 1}, {"id": 1}], "next_page_offset": None}
        ):
            with self.assertRaisesRegex(RuntimeError, "Duplicate"):
                list(audit.rows(audit.RAW))
        with patch.object(
            audit,
            "request",
            side_effect=[
                {"points": [{"id": 1}], "next_page_offset": "x"},
                {"points": [{"id": 2}], "next_page_offset": "x"},
            ],
        ):
            with self.assertRaisesRegex(RuntimeError, "Repeated"):
                list(audit.rows(audit.RAW))

    def test_write_or_nonlocal_endpoint_unrepresentable(self):
        with patch.object(audit.http.client, "HTTPConnection") as network:
            with self.assertRaises(ValueError):
                audit.request(audit.RAW, "upsert", {})
            with self.assertRaises(ValueError):
                audit.request("https://other.example", "scroll", {})
            network.assert_not_called()
        with patch.object(audit.http.client, "HTTPConnection") as connection:
            connection.return_value.getresponse.return_value.status = 302
            with self.assertRaisesRegex(RuntimeError, "redirects are refused"):
                audit.request(audit.RAW, "count", {"exact": True})
            connection.assert_called_once_with("127.0.0.1", 6333, timeout=15)
            connection.return_value.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
