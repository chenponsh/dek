import json
import tempfile
import unittest
from pathlib import Path

from web.source_requests import SourceRequestError, SourceRequestStore, normalize_source_url


ACTOR = "hmac-sha256:" + "1" * 64
WORKER = "hmac-sha256:" + "2" * 64


class SourceRequestStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "source-requests.jsonl"
        self.now = 1_800_000_000
        self.store = SourceRequestStore(self.path, b"source-request-key-0123456789", lambda: self.now)

    def tearDown(self):
        self.temporary.cleanup()

    def test_feedback_loop_requires_a_fresh_preview_before_confirmation(self):
        created = self.store.create(" 国家药监局 问答 ", "https://Example.COM/list#top", ACTOR)
        request_id = created["request_id"]
        first = self.store.add_preview(request_id, "detector-v1", [{
            "title": "问题一", "question": "问题一？", "answer": "答案一。",
            "date": "2026-12-01", "source_url": "https://example.com/1",
        }], WORKER)
        self.store.add_feedback(request_id, "incomplete_content", "答案缺少第二段", ACTOR)
        with self.assertRaisesRegex(SourceRequestError, "stale"):
            self.store.confirm(request_id, first["event_id"], ACTOR)
        second = self.store.add_preview(request_id, "detector-v2", [{
            "title": "问题一", "question": "问题一？", "answer": "答案一。第二段。", "date": "2026-12-01",
            "source_url": "https://example.com/1",
        }], WORKER)
        confirmed = self.store.confirm(request_id, second["event_id"], ACTOR)
        self.assertEqual(confirmed["event"], "confirmed")
        self.assertEqual([event["event"] for event in self.store.events(request_id)], [
            "created", "preview_ready", "feedback", "preview_ready", "confirmed",
        ])

    def test_store_fails_closed_when_an_event_is_modified(self):
        self.store.create("来源", "https://example.com/", ACTOR)
        event = json.loads(self.path.read_text(encoding="utf-8"))
        event["data"]["name"] = "被篡改"
        self.path.write_text(json.dumps(event, ensure_ascii=False) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(SourceRequestError, "corrupt"):
            list(self.store.events())

    def test_invalid_transition_is_rejected(self):
        request_id = self.store.create("来源", "https://example.com/", ACTOR)["request_id"]
        with self.assertRaisesRegex(SourceRequestError, "transition"):
            self.store.add_feedback(request_id, "wrong_title", "", ACTOR)

    def test_private_literal_and_credentials_are_rejected(self):
        for value in ("http://127.0.0.1/x", "http://[::1]/x", "https://user:pass@example.com/x", "ftp://example.com/x"):
            with self.subTest(value=value), self.assertRaises(SourceRequestError):
                normalize_source_url(value)

    def test_fragment_is_removed_and_host_is_canonical(self):
        self.assertEqual(normalize_source_url("https://Example.COM/a?q=1#part"), "https://example.com/a?q=1")


if __name__ == "__main__":
    unittest.main()
