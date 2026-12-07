"""Optional one-time-code bridge from the existing WeChat mini-program."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable

from .auth import KNOWN_PERMISSIONS, sign_claim


class MiniAppLoginError(RuntimeError):
    pass


def _https_url(value: str) -> str:
    try:
        parts = urllib.parse.urlsplit(value)
        port = parts.port
    except (TypeError, ValueError) as exc:
        raise ValueError("mini-program exchange URL is invalid") from exc
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment or port not in {None, 443}):
        raise ValueError("mini-program exchange URL must be an HTTPS URL on port 443")
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_json(request: urllib.request.Request, timeout: float) -> dict:
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(64 * 1024 + 1)
            if len(raw) > 64 * 1024:
                raise MiniAppLoginError("response_too_large")
            value = json.loads(raw)
    except urllib.error.HTTPError as error:
        raise MiniAppLoginError(f"exchange_http_{error.code}") from None
    except MiniAppLoginError:
        raise
    except Exception:
        raise MiniAppLoginError("exchange_failed") from None
    if not isinstance(value, dict):
        raise MiniAppLoginError("exchange_response_invalid")
    return value


@dataclass(frozen=True)
class MiniAppLoginResult:
    user_id: str
    display_name: str
    permissions: frozenset[str]
    return_path: str
    claim: str


class MiniAppGateway:
    """Consumes an opaque code through the mini-program backend and mints a DEK session."""

    def __init__(
        self, exchange_url: str, exchange_secret: str, claim_secret: bytes, *,
        audience: str = "dek", timeout: float = 5,
        request_json: Callable[[urllib.request.Request, float], dict] = _open_json,
    ):
        if (not isinstance(exchange_secret, str) or not 16 <= len(exchange_secret) <= 4096
                or any(ord(char) < 33 or ord(char) == 127 for char in exchange_secret)):
            raise ValueError("mini-program exchange secret is invalid")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", audience):
            raise ValueError("mini-program audience is invalid")
        self.exchange_url = _https_url(exchange_url)
        self.exchange_secret = exchange_secret
        self.claim_secret = claim_secret
        self.audience = audience
        self.timeout = timeout
        self.request_json = request_json

    def exchange(self, code: str, return_path: str, *, now: int | None = None) -> MiniAppLoginResult:
        now = int(time.time()) if now is None else now
        if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{20,512}", code):
            raise MiniAppLoginError("code_invalid")
        if not isinstance(return_path, str) or not return_path.startswith("/") or return_path.startswith("//"):
            return_path = "/"
        body = json.dumps({"code": code, "audience": self.audience}, separators=(",", ":")).encode()
        profile = self.request_json(urllib.request.Request(
            self.exchange_url, body,
            {"Authorization": "Bearer " + self.exchange_secret, "Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        ), self.timeout)
        phone = profile.get("phone")
        display_name = profile.get("name")
        permissions = profile.get("permissions")
        if (not isinstance(phone, str) or not re.fullmatch(r"\+?[0-9]{6,20}", phone)
                or not isinstance(display_name, str) or not display_name or len(display_name) > 100
                or any(ord(char) < 32 or ord(char) == 127 for char in display_name)
                or not isinstance(permissions, list)
                or any(not isinstance(item, str) or item not in KNOWN_PERMISSIONS for item in permissions)
                or len(set(permissions)) != len(permissions)
                or "KB_READ" not in permissions):
            raise MiniAppLoginError("identity_invalid")
        digest = hmac.new(self.claim_secret, ("miniapp-phone:" + phone).encode(), hashlib.sha256).hexdigest()
        user_id = "mp:" + digest[:40]
        permission_set = frozenset(permissions)
        claim = sign_claim({
            "user_id": user_id, "display_name": display_name, "kbot_allowed": True,
            "permissions": sorted(permission_set), "identity_source": "miniapp", "exp": now + 8 * 3600,
        }, self.claim_secret)
        return MiniAppLoginResult(user_id, display_name, permission_set, return_path, claim)
