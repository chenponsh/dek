import json
import unittest

from web.auth import authorize_claim
from web.miniapp_portal import MiniAppGateway, MiniAppLoginError


class FakeJSON:
    def __init__(self, profile):
        self.profile = profile
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append((request, timeout))
        return self.profile


class MiniAppPortalTests(unittest.TestCase):
    def setUp(self):
        self.secret = b"internal-claim-key-0123456789"
        self.profile = {
            "phone": "13800138000", "name": "销售同事",
            "permissions": ["KB_READ", "KB_SOURCE_MANAGE"],
        }
        self.transport = FakeJSON(self.profile)
        self.gateway = MiniAppGateway(
            "https://mini.example/internal/dek/exchange", "server-shared-secret-012345",
            self.secret, request_json=self.transport,
        )

    def test_code_is_exchanged_server_side_and_phone_is_not_stored_in_claim(self):
        code = "opaque-single-use-code-123456"
        result = self.gateway.exchange(code, "/review/source-requests", now=1_900_000_000)
        decision = authorize_claim(result.claim, self.secret, now=1_900_000_001)
        request = self.transport.requests[0][0]
        self.assertEqual(json.loads(request.data), {"code": code, "audience": "dek"})
        self.assertEqual(request.get_header("Authorization"), "Bearer server-shared-secret-012345")
        self.assertEqual(result.return_path, "/review/source-requests")
        self.assertTrue(decision.user_id.startswith("mp:"))
        self.assertNotIn("13800138000", result.claim)
        self.assertTrue(decision.has("KB_SOURCE_MANAGE"))
        self.assertFalse(decision.has("KB_REVIEW"))
        self.assertEqual(decision.identity_source, "miniapp")

    def test_code_and_identity_fields_are_strict(self):
        with self.assertRaisesRegex(MiniAppLoginError, "code"):
            self.gateway.exchange("short", "/")
        for profile in (
            {**self.profile, "permissions": ["KB_REVIEW"]},
            {**self.profile, "permissions": ["KB_READ", "SHELL_ACCESS"]},
            {**self.profile, "permissions": ["KB_READ", "KB_READ"]},
            {**self.profile, "phone": "not-a-phone"},
        ):
            with self.subTest(profile=profile), self.assertRaisesRegex(MiniAppLoginError, "identity"):
                MiniAppGateway(
                    "https://mini.example/exchange", "server-shared-secret-012345", self.secret,
                    request_json=FakeJSON(profile),
                ).exchange("opaque-single-use-code-123456", "/")

    def test_exchange_endpoint_must_be_https_without_embedded_credentials(self):
        for url in ("http://mini.example/exchange", "https://user:pass@mini.example/exchange", "https://mini.example/exchange#fragment"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                MiniAppGateway(url, "server-shared-secret-012345", self.secret)

    def test_external_return_path_is_replaced_with_root(self):
        result = self.gateway.exchange("opaque-single-use-code-123456", "//evil.example")
        self.assertEqual(result.return_path, "/")


if __name__ == "__main__":
    unittest.main()
