"""Signed business workflow for proposing and refining new data sources."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import urlsplit, urlunsplit

from .review_records import ReviewError, append_record, queue_lock


MAX_EVENT_BYTES = 128 * 1024
REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{20,80}$")
ACTOR_DIGEST = re.compile(r"^hmac-sha256:[0-9a-f]{64}$")
ISSUE_CODES = frozenset({"wrong_title", "incomplete_content", "wrong_date", "irrelevant", "missing", "pagination", "other"})
TERMINAL_STATES = frozenset({"confirmed", "cancelled"})


class SourceRequestError(ReviewError):
    pass


def normalize_source_url(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 2048:
        raise SourceRequestError("source URL is invalid")
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError as exc:
        raise SourceRequestError("source URL is invalid") from exc
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise SourceRequestError("source URL is invalid")
    if port is not None and port not in {80, 443}:
        raise SourceRequestError("source URL port is not allowed")
    try:
        host = parts.hostname.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise SourceRequestError("source URL host is invalid") from exc
    if len(host) > 253 or not re.fullmatch(r"[a-z0-9.-]+", host) or ".." in host:
        raise SourceRequestError("source URL host is invalid")
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise SourceRequestError("source URL cannot target a private address")
    netloc = host + (f":{port}" if port is not None else "")
    path = parts.path or "/"
    if any(ord(character) < 32 for character in path + parts.query):
        raise SourceRequestError("source URL contains control characters")
    return urlunsplit((parts.scheme, netloc, path, parts.query, ""))


def normalize_source_name(value: object) -> str:
    if not isinstance(value, str):
        raise SourceRequestError("source name is invalid")
    cleaned = " ".join(value.split())
    if not cleaned or len(cleaned) > 80 or any(not character.isprintable() for character in cleaned):
        raise SourceRequestError("source name is invalid")
    return cleaned


def _canonical(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _event_digest(event: dict) -> str:
    return "sha256:" + hashlib.sha256(_canonical(event)).hexdigest()


def _event_mac(event: dict, key: bytes) -> str:
    unsigned = dict(event)
    unsigned.pop("event_mac", None)
    derived = hmac.new(key, b"dek-source-request-events-v1", hashlib.sha256).digest()
    return "hmac-sha256:" + hmac.new(derived, b"event\0" + _canonical(unsigned), hashlib.sha256).hexdigest()


def _bounded_text(value: object, limit: int, *, required: bool = False) -> bool:
    if not isinstance(value, str) or (required and not value):
        return False
    try:
        return len(value.encode("utf-8")) <= limit
    except UnicodeEncodeError:
        return False


def _validate_samples(value: object) -> bool:
    if not isinstance(value, list) or not 1 <= len(value) <= 10:
        return False
    required = {"title", "question", "answer", "date", "source_url"}
    for sample in value:
        if not isinstance(sample, dict) or set(sample) != required:
            return False
        if not (_bounded_text(sample["title"], 1000)
                and _bounded_text(sample["question"], 1000, required=True)
                and _bounded_text(sample["answer"], 4000, required=True)):
            return False
        if sample["date"]:
            try:
                datetime.strptime(sample["date"], "%Y-%m-%d")
            except (TypeError, ValueError):
                return False
        try:
            if normalize_source_url(sample["source_url"]) != sample["source_url"]:
                return False
        except SourceRequestError:
            return False
    return True


def validate_event(event: object, key: bytes) -> dict:
    if not isinstance(event, dict) or set(event) != {
        "schema_version", "record_type", "request_id", "event_id", "created_at",
        "actor_digest", "event", "previous_event_sha256", "data", "event_mac",
    }:
        raise SourceRequestError("source request event schema is invalid")
    if event.get("schema_version") != 1 or event.get("record_type") != "source_request_event":
        raise SourceRequestError("source request event schema is invalid")
    if not REQUEST_ID.fullmatch(str(event.get("request_id", ""))) or not REQUEST_ID.fullmatch(str(event.get("event_id", ""))):
        raise SourceRequestError("source request identifier is invalid")
    try:
        created = datetime.fromisoformat(event["created_at"])
    except (TypeError, ValueError) as exc:
        raise SourceRequestError("source request timestamp is invalid") from exc
    if created.tzinfo is None or not ACTOR_DIGEST.fullmatch(str(event.get("actor_digest", ""))):
        raise SourceRequestError("source request actor is invalid")
    previous = event.get("previous_event_sha256")
    if not isinstance(previous, str) or (previous and not re.fullmatch(r"sha256:[0-9a-f]{64}", previous)):
        raise SourceRequestError("source request chain is invalid")
    data = event.get("data")
    kind = event.get("event")
    if not isinstance(data, dict):
        raise SourceRequestError("source request data is invalid")
    if kind == "created":
        if set(data) != {"name", "url"} or normalize_source_name(data.get("name")) != data.get("name") or normalize_source_url(data.get("url")) != data.get("url"):
            raise SourceRequestError("source request data is invalid")
    elif kind == "preview_ready":
        if set(data) != {"analysis_version", "samples"} or not _bounded_text(data.get("analysis_version"), 80, required=True) or not _validate_samples(data.get("samples")):
            raise SourceRequestError("source preview is invalid")
    elif kind == "feedback":
        if set(data) != {"issue_code", "comment"} or data.get("issue_code") not in ISSUE_CODES or not _bounded_text(data.get("comment"), 1000):
            raise SourceRequestError("source feedback is invalid")
    elif kind == "needs_technical":
        if set(data) != {"reason"} or not _bounded_text(data.get("reason"), 1000, required=True):
            raise SourceRequestError("technical handoff reason is invalid")
    elif kind == "confirmed":
        if set(data) != {"preview_event_id"} or not REQUEST_ID.fullmatch(str(data.get("preview_event_id", ""))):
            raise SourceRequestError("source confirmation is invalid")
    elif kind == "cancelled":
        if set(data) != {"reason"} or not _bounded_text(data.get("reason"), 1000):
            raise SourceRequestError("source cancellation is invalid")
    else:
        raise SourceRequestError("source request event type is invalid")
    supplied = event.get("event_mac")
    if not isinstance(supplied, str) or not hmac.compare_digest(supplied, _event_mac(event, key)):
        raise SourceRequestError("source request event signature is invalid")
    if len(_canonical(event)) > MAX_EVENT_BYTES:
        raise SourceRequestError("source request event is too large")
    return dict(event)


class SourceRequestStore:
    """Append-only, MAC-bound source onboarding events."""

    def __init__(self, path: Path, key: bytes, clock: Callable[[], float]):
        if len(key) < 16:
            raise ValueError("source request key must be at least 16 bytes")
        self.path = Path(path)
        self.key = key
        self.clock = clock

    def _events_locked(self) -> list[dict]:
        try:
            lines = self.path.read_bytes().splitlines()
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise SourceRequestError("source request store is unreadable", "500 Internal Server Error") from exc
        events: list[dict] = []
        previous_by_request: dict[str, str] = {}
        seen_event_ids: set[str] = set()
        for raw in lines:
            if not raw.strip() or len(raw) > MAX_EVENT_BYTES:
                raise SourceRequestError("source request store is corrupt", "500 Internal Server Error")
            try:
                event = validate_event(json.loads(raw.decode("utf-8")), self.key)
            except (UnicodeDecodeError, json.JSONDecodeError, SourceRequestError) as exc:
                raise SourceRequestError("source request store is corrupt", "500 Internal Server Error") from exc
            request_id = event["request_id"]
            if event["event_id"] in seen_event_ids or event["previous_event_sha256"] != previous_by_request.get(request_id, ""):
                raise SourceRequestError("source request chain is corrupt", "500 Internal Server Error")
            seen_event_ids.add(event["event_id"])
            previous_by_request[request_id] = _event_digest(event)
            events.append(event)
        return events

    def events(self, request_id: str | None = None) -> Iterator[dict]:
        with queue_lock(self.path, read_only=self.path.exists()):
            events = self._events_locked()
        return iter(event for event in events if request_id is None or event["request_id"] == request_id)

    @staticmethod
    def _state(events: list[dict]) -> str:
        return events[-1]["event"] if events else ""

    def _append(self, request_id: str, actor_digest: str, kind: str, data: dict, allowed: set[str]) -> dict:
        if not ACTOR_DIGEST.fullmatch(actor_digest):
            raise SourceRequestError("source request actor is invalid")
        with queue_lock(self.path):
            all_events = self._events_locked()
            request_events = [event for event in all_events if event["request_id"] == request_id]
            state = self._state(request_events)
            if state not in allowed:
                raise SourceRequestError("source request transition is not allowed", "409 Conflict")
            event = {
                "schema_version": 1,
                "record_type": "source_request_event",
                "request_id": request_id,
                "event_id": secrets.token_urlsafe(24),
                "created_at": datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(timespec="seconds"),
                "actor_digest": actor_digest,
                "event": kind,
                "previous_event_sha256": _event_digest(request_events[-1]) if request_events else "",
                "data": data,
            }
            event["event_mac"] = _event_mac(event, self.key)
            validate_event(event, self.key)
            append_record(self.path, event, already_locked=True)
        return event

    def create(self, name: object, url: object, actor_digest: str) -> dict:
        request_id = secrets.token_urlsafe(24)
        return self._append(request_id, actor_digest, "created", {
            "name": normalize_source_name(name), "url": normalize_source_url(url),
        }, {""})

    def add_preview(self, request_id: str, analysis_version: str, samples: list[dict], actor_digest: str) -> dict:
        return self._append(request_id, actor_digest, "preview_ready", {
            "analysis_version": analysis_version, "samples": samples,
        }, {"created", "feedback", "needs_technical"})

    def add_feedback(self, request_id: str, issue_code: str, comment: str, actor_digest: str) -> dict:
        return self._append(request_id, actor_digest, "feedback", {
            "issue_code": issue_code, "comment": comment.strip(),
        }, {"preview_ready"})

    def needs_technical(self, request_id: str, reason: str, actor_digest: str) -> dict:
        return self._append(request_id, actor_digest, "needs_technical", {"reason": reason.strip()}, {"created", "feedback"})

    def confirm(self, request_id: str, preview_event_id: str, actor_digest: str) -> dict:
        events = list(self.events(request_id))
        if not events or events[-1]["event"] != "preview_ready" or events[-1]["event_id"] != preview_event_id:
            raise SourceRequestError("source preview is stale", "409 Conflict")
        return self._append(request_id, actor_digest, "confirmed", {"preview_event_id": preview_event_id}, {"preview_ready"})

    def cancel(self, request_id: str, reason: str, actor_digest: str) -> dict:
        return self._append(request_id, actor_digest, "cancelled", {"reason": reason.strip()}, {
            "created", "preview_ready", "feedback", "needs_technical",
        })
