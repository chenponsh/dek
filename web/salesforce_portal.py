"""Optional OAuth/OIDC bridge from a Salesforce-backed mini-program portal."""
from __future__ import annotations

import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable

from .auth import KNOWN_PERMISSIONS, sign_claim
from .dingtalk_gateway import MemoryStateStore


class PortalLoginError(RuntimeError):
    pass


def _https_url(value: str, label: str) -> str:
    try:
        parts = urllib.parse.urlsplit(value)
        port = parts.port
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} is invalid") from exc
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment or port not in {None, 443}):
        raise ValueError(f"{label} must be a public HTTPS URL")
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_json(request: urllib.request.Request, timeout: float) -> dict:
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(64 * 1024 + 1)
            if len(raw) > 64 * 1024:
                raise PortalLoginError("salesforce_response_too_large")
            value = json.loads(raw)
    except urllib.error.HTTPError as error:
        raise PortalLoginError(f"salesforce_http_{error.code}") from None
    except PortalLoginError:
        raise
    except Exception:
        raise PortalLoginError("salesforce_request_failed") from None
    if not isinstance(value, dict):
        raise PortalLoginError("salesforce_response_invalid")
    return value


class SalesforceOIDCClient:
    """Small standards-based client; it never exposes Salesforce tokens to the browser."""

    def __init__(
        self, client_id: str, client_secret: str, token_url: str, userinfo_url: str,
        *, permission_claim: str = "dek_permissions", timeout: float = 10,
        request_json: Callable[[urllib.request.Request, float], dict] = _open_json,
    ):
        if not isinstance(client_id, str) or not client_id or len(client_id) > 512:
            raise ValueError("Salesforce client ID is invalid")
        if (not isinstance(client_secret, str) or len(client_secret) < 16 or len(client_secret) > 4096
                or any(ord(char) < 33 or ord(char) == 127 for char in client_secret)):
            raise ValueError("Salesforce client secret is invalid")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", permission_claim):
            raise ValueError("Salesforce permission claim is invalid")
        self.client_id, self.client_secret = client_id, client_secret
        self.token_url = _https_url(token_url, "Salesforce token URL")
        self.userinfo_url = _https_url(userinfo_url, "Salesforce userinfo URL")
        self.permission_claim, self.timeout, self.request_json = permission_claim, timeout, request_json

    def identity(self, code: str, redirect_uri: str) -> tuple[str, str, frozenset[str]]:
        if not isinstance(code, str) or not 8 <= len(code) <= 4096 or any(ord(char) < 33 for char in code):
            raise PortalLoginError("salesforce_code_invalid")
        body = urllib.parse.urlencode({
            "grant_type": "authorization_code", "code": code,
            "client_id": self.client_id, "client_secret": self.client_secret,
            "redirect_uri": redirect_uri,
        }).encode("ascii")
        token = self.request_json(urllib.request.Request(
            self.token_url, body, {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, method="POST",
        ), self.timeout)
        access_token, token_type = token.get("access_token"), token.get("token_type")
        if (not isinstance(access_token, str) or not 16 <= len(access_token) <= 8192
                or any(ord(char) < 33 or ord(char) == 127 for char in access_token)
                or not isinstance(token_type, str) or token_type.lower() != "bearer"):
            raise PortalLoginError("salesforce_token_invalid")
        profile = self.request_json(urllib.request.Request(
            self.userinfo_url, headers={"Authorization": "Bearer " + access_token, "Accept": "application/json"}, method="GET",
        ), self.timeout)
        user_id = profile.get("sub")
        display_name = profile.get("name") or profile.get("preferred_username") or "同事"
        raw_permissions = profile.get(self.permission_claim)
        permissions = raw_permissions.split() if isinstance(raw_permissions, str) else raw_permissions
        if (not isinstance(user_id, str) or not user_id or len(user_id) > 180
                or any(ord(char) < 32 for char in user_id)
                or not isinstance(display_name, str) or not display_name or len(display_name) > 100
                or any(ord(char) < 32 for char in display_name)
                or not isinstance(permissions, list)
                or any(not isinstance(item, str) or item not in KNOWN_PERMISSIONS for item in permissions)
                or len(set(permissions)) != len(permissions)
                or "KB_READ" not in permissions):
            raise PortalLoginError("salesforce_identity_invalid")
        return user_id, display_name, frozenset(permissions)


@dataclass(frozen=True)
class PortalLoginResult:
    user_id: str
    display_name: str
    permissions: frozenset[str]
    return_path: str
    claim: str


class SalesforcePortalGateway:
    def __init__(
        self, client_id: str, authorize_url: str, redirect_uri: str, claim_secret: bytes,
        client: SalesforceOIDCClient, states: MemoryStateStore, *, scope: str = "openid profile",
    ):
        self.client_id = client_id
        self.authorize_url = _https_url(authorize_url, "Salesforce authorize URL")
        self.redirect_uri = _https_url(redirect_uri, "Salesforce redirect URI")
        if not re.fullmatch(r"[A-Za-z0-9._:/ -]{1,300}", scope):
            raise ValueError("Salesforce OAuth scope is invalid")
        self.claim_secret, self.client, self.states, self.scope = claim_secret, client, states, scope

    def login_url(self, return_path: str, *, browser_id: str, now: int | None = None) -> str:
        now = int(time.time()) if now is None else now
        if not isinstance(return_path, str) or not return_path.startswith("/") or return_path.startswith("//"):
            return_path = "/"
        state = secrets.token_urlsafe(32)
        self.states.put(state, now + 300, return_path, browser_id)
        query = urllib.parse.urlencode({
            "response_type": "code", "client_id": self.client_id,
            "redirect_uri": self.redirect_uri, "scope": self.scope, "state": state,
        })
        separator = "&" if urllib.parse.urlsplit(self.authorize_url).query else "?"
        return self.authorize_url + separator + query

    def callback(self, code: str, state: str, *, browser_id: str, now: int | None = None) -> PortalLoginResult:
        now = int(time.time()) if now is None else now
        return_path = self.states.consume(state, now, browser_id)
        if return_path is None:
            raise PortalLoginError("salesforce_state_invalid")
        external_user_id, display_name, permissions = self.client.identity(code, self.redirect_uri)
        user_id = "sf:" + external_user_id
        expires = now + 8 * 3600
        claim = sign_claim({
            "user_id": user_id, "display_name": display_name, "kbot_allowed": True,
            "permissions": sorted(permissions), "identity_source": "salesforce", "exp": expires,
        }, self.claim_secret)
        return PortalLoginResult(user_id, display_name, permissions, return_path, claim)
