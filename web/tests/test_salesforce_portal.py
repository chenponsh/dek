import unittest
from urllib.parse import parse_qs, urlsplit

from web.auth import authorize_claim
from web.dingtalk_gateway import MemoryStateStore
from web.salesforce_portal import PortalLoginError, SalesforceOIDCClient, SalesforcePortalGateway


class FakeJSON:
    def __init__(self, profile):
        self.profile = profile
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append((request, timeout))
        if len(self.requests) == 1:
            return {"access_token": "a" * 32, "token_type": "Bearer"}
        return self.profile


class SalesforcePortalTests(unittest.TestCase):
    def setUp(self):
        self.secret = b"internal-claim-key-0123456789"
        self.profile = {
            "sub": "005xx000001", "name": "销售同事",
            "dek_permissions": ["KB_READ", "KB_SOURCE_MANAGE"],
        }
        self.transport = FakeJSON(self.profile)
        self.client = SalesforceOIDCClient(
            "connected-app-id", "connected-app-secret-012345",
            "https://example.my.salesforce.com/services/oauth2/token",
            "https://example.my.salesforce.com/services/oauth2/userinfo",
            request_json=self.transport,
        )
        self.states = MemoryStateStore(clock=lambda: 1_900_000_000)
        self.gateway = SalesforcePortalGateway(
            "connected-app-id", "https://example.my.salesforce.com/services/oauth2/authorize",
            "https://regkb.example/auth/salesforce/callback", self.secret, self.client, self.states,
        )

    def test_authorization_code_is_browser_bound_and_tokens_stay_server_side(self):
        url = self.gateway.login_url("/review/source-requests", browser_id="browser-1", now=1_900_000_000)
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["client_id"], ["connected-app-id"])
        self.assertNotIn("connected-app-secret", url)
        state = query["state"][0]
        with self.assertRaisesRegex(PortalLoginError, "state"):
            self.gateway.callback("authorization-code", state, browser_id="other", now=1_900_000_001)

        url = self.gateway.login_url("/review/source-requests", browser_id="browser-1", now=1_900_000_000)
        state = parse_qs(urlsplit(url).query)["state"][0]
        result = self.gateway.callback("authorization-code", state, browser_id="browser-1", now=1_900_000_001)
        decision = authorize_claim(result.claim, self.secret, now=1_900_000_002)
        self.assertEqual(result.return_path, "/review/source-requests")
        self.assertEqual(decision.user_id, "sf:005xx000001")
        self.assertTrue(decision.has("KB_SOURCE_MANAGE"))
        self.assertFalse(decision.has("KB_REVIEW"))
        self.assertEqual(self.transport.requests[0][0].full_url, self.client.token_url)
        self.assertEqual(self.transport.requests[1][0].get_header("Authorization"), "Bearer " + "a" * 32)

    def test_read_permission_and_known_permission_names_are_mandatory(self):
        for permissions in (["KB_REVIEW"], ["KB_READ", "SHELL_ACCESS"], ["KB_READ", "KB_READ"]):
            with self.subTest(permissions=permissions):
                transport = FakeJSON({**self.profile, "dek_permissions": permissions})
                client = SalesforceOIDCClient(
                    "client", "connected-app-secret-012345", "https://sf.example/token",
                    "https://sf.example/userinfo", request_json=transport,
                )
                with self.assertRaisesRegex(PortalLoginError, "identity"):
                    client.identity("authorization-code", "https://regkb.example/auth/salesforce/callback")

    def test_endpoints_must_be_https_without_embedded_credentials(self):
        for url in ("http://sf.example/token", "https://user:pass@sf.example/token", "https://sf.example/token#fragment"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                SalesforceOIDCClient("client", "connected-app-secret-012345", url, "https://sf.example/userinfo")


if __name__ == "__main__":
    unittest.main()
