import re
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode

from web.review import MemoryFormNonceStore, ReviewError
from web.source_onboarding import SourceOnboarding
from web.source_requests import SourceRequestStore


WORKER = "hmac-sha256:" + "2" * 64
SAMPLE = [{
    "title": "如何办理药品补充申请？", "question": "如何办理药品补充申请？",
    "answer": "申请人应提交完整、准确且可追溯的申报资料。",
    "date": "2026-12-01", "source_url": "https://example.com/1",
}]


class SourceOnboardingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.now = 1_900_000_000
        self.nonces = MemoryFormNonceStore(clock=lambda: self.now)
        self.store = SourceRequestStore(
            Path(self.temporary.name) / "requests.jsonl",
            b"source-onboarding-key-012345", lambda: self.now,
        )
        self.controller = SourceOnboarding(
            self.store, self.nonces, b"audit-key-0123456789abcdef", lambda: self.now,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def _nonce(self, page: str, binding: str) -> str:
        match = re.search(r'name="nonce" value="([^"]+)"[^>]*><input type="hidden" name="binding" value="' + re.escape(binding), page)
        self.assertIsNotNone(match)
        return match.group(1)

    def _submit(self, values):
        return self.controller.submit(
            urlencode(values).encode(), session_id="session-1", user_id="reviewer-1",
        )

    def test_paste_url_creates_non_activating_request(self):
        page = self.controller.render("session-1").decode()
        self.assertIn("不会直接修改或发布知识库", page)
        nonce = self._nonce(page, "source:new")
        request_id, notice = self._submit({
            "nonce": nonce, "binding": "source:new", "action": "create",
            "name": "", "url": "https://Example.com/list#top",
        })
        event = list(self.store.events(request_id))[-1]
        self.assertEqual(event["event"], "created")
        self.assertEqual(event["data"]["name"], "example.com")
        self.assertEqual(notice, "created")

    def test_feedback_and_confirmation_are_bound_to_latest_preview(self):
        created = self.store.create("来源", "https://example.com/list", WORKER)
        request_id = created["request_id"]
        preview = self.store.add_preview(request_id, "v1", SAMPLE, WORKER)
        page = self.controller.render("session-1").decode()
        binding = f"source:{request_id}:{preview['event_id']}"
        nonce = self._nonce(page, binding)
        self._submit({
            "nonce": nonce, "binding": binding, "action": "feedback", "request_id": request_id,
            "issue_code": "wrong_title", "comment": "标题含网站名称",
        })
        self.assertEqual(list(self.store.events(request_id))[-1]["event"], "feedback")
        with self.assertRaisesRegex(ReviewError, "nonce|stale"):
            self._submit({
                "nonce": nonce, "binding": binding, "action": "confirm", "request_id": request_id,
                "preview_event_id": preview["event_id"],
            })

    def test_confirm_only_records_waiting_for_activation(self):
        created = self.store.create("来源", "https://example.com/list", WORKER)
        request_id = created["request_id"]
        preview = self.store.add_preview(request_id, "v1", SAMPLE, WORKER)
        page = self.controller.render("session-1").decode()
        binding = f"source:{request_id}:{preview['event_id']}"
        nonce = self._nonce(page, binding)
        _, notice = self._submit({
            "nonce": nonce, "binding": binding, "action": "confirm", "request_id": request_id,
            "preview_event_id": preview["event_id"],
        })
        self.assertEqual(notice, "confirmed")
        self.assertEqual(list(self.store.events(request_id))[-1]["event"], "confirmed")


if __name__ == "__main__":
    unittest.main()
