import tempfile
import unittest
from pathlib import Path

from web.source_requests import SourceRequestStore
from web.source_worker import process_pending


ACTOR = "hmac-sha256:" + "1" * 64
WORKER = "hmac-sha256:" + "2" * 64
SAMPLE = [{
    "title": "标题", "question": "如何办理药品补充申请？",
    "answer": "申请人应当提交完整、准确且可追溯的申报资料。",
    "date": "2026-12-01", "source_url": "https://example.com/1",
}]


class SourceWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = SourceRequestStore(
            Path(self.temporary.name) / "requests.jsonl",
            b"source-worker-test-key-012345", lambda: 1_800_000_000,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_created_request_receives_preview_and_second_run_is_idle(self):
        request_id = self.store.create("来源", "https://example.com/list", ACTOR)["request_id"]
        analyzer = lambda *_args, **_kwargs: SAMPLE
        self.assertEqual(process_pending(self.store, WORKER, analyzer=analyzer)["previewed"], 1)
        self.assertEqual(process_pending(self.store, WORKER, analyzer=analyzer)["previewed"], 0)
        self.assertEqual(list(self.store.events(request_id))[-1]["event"], "preview_ready")

    def test_irrelevant_feedback_skips_previous_samples(self):
        request_id = self.store.create("来源", "https://example.com/list", ACTOR)["request_id"]
        self.store.add_preview(request_id, "v1", SAMPLE, WORKER)
        self.store.add_feedback(request_id, "irrelevant", "换一批", ACTOR)
        replacement = [{**SAMPLE[0], "source_url": "https://example.com/2"}]
        seen = []
        def analyzer(*_args, **kwargs):
            seen.extend(kwargs["skip_urls"])
            return replacement
        process_pending(self.store, WORKER, analyzer=analyzer)
        self.assertEqual(seen, ["https://example.com/1"])
        self.assertEqual(list(self.store.events(request_id))[-1]["data"]["samples"], replacement)

    def test_unchanged_retry_is_handed_to_technical_maintainer(self):
        request_id = self.store.create("来源", "https://example.com/list", ACTOR)["request_id"]
        self.store.add_preview(request_id, "v1", SAMPLE, WORKER)
        self.store.add_feedback(request_id, "wrong_title", "标题不对", ACTOR)
        summary = process_pending(self.store, WORKER, analyzer=lambda *_args, **_kwargs: SAMPLE)
        self.assertEqual(summary["technical"], 1)
        self.assertEqual(list(self.store.events(request_id))[-1]["event"], "needs_technical")

    def test_pagination_feedback_is_not_guessed(self):
        request_id = self.store.create("来源", "https://example.com/list", ACTOR)["request_id"]
        self.store.add_preview(request_id, "v1", SAMPLE, WORKER)
        self.store.add_feedback(request_id, "pagination", "第二页缺失", ACTOR)
        process_pending(self.store, WORKER, analyzer=lambda *_args, **_kwargs: self.fail("must not analyze"))
        self.assertEqual(list(self.store.events(request_id))[-1]["event"], "needs_technical")


if __name__ == "__main__":
    unittest.main()
