"""Durable single-use form nonces for restart-transparent review deploys."""
from __future__ import annotations

import json
import os
import secrets
import stat
import time
from pathlib import Path

from .review_records import ReviewError, queue_lock


MAX_STATE_BYTES = 4 * 1024 * 1024


class FileFormNonceStore:
    """Bounded, process-safe nonce state that survives service restarts."""

    def __init__(self, path: Path, max_items: int = 4096, clock=time.time):
        if max_items < 1:
            raise ValueError("max_items must be positive")
        self.path = Path(os.path.abspath(path))
        self._max_items = max_items
        self._clock = clock

    @staticmethod
    def _valid_text(value: object, limit: int, *, required: bool = False) -> bool:
        if not isinstance(value, str) or (required and not value):
            return False
        try:
            return len(value.encode("utf-8")) <= limit
        except UnicodeEncodeError:
            return False

    def _read_locked(self) -> dict[str, list]:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(self.path, flags)
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise ReviewError("form nonce state is unavailable", "500 Internal Server Error") from exc
        try:
            details = os.fstat(descriptor)
            if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1 or details.st_size > MAX_STATE_BYTES:
                raise ReviewError("form nonce state is unsafe", "500 Internal Server Error")
            raw = bytearray()
            while len(raw) <= MAX_STATE_BYTES:
                chunk = os.read(descriptor, min(65536, MAX_STATE_BYTES + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
            if len(raw) > MAX_STATE_BYTES:
                raise ReviewError("form nonce state is too large", "500 Internal Server Error")
        finally:
            os.close(descriptor)
        try:
            value = json.loads(bytes(raw).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ReviewError("form nonce state is invalid", "500 Internal Server Error") from exc
        items = value.get("items") if isinstance(value, dict) and value.get("version") == 1 else None
        if not isinstance(items, dict) or len(items) > self._max_items:
            raise ReviewError("form nonce state is invalid", "500 Internal Server Error")
        for nonce, item in items.items():
            if not (
                self._valid_text(nonce, 128, required=True)
                and isinstance(item, list) and len(item) == 4
                and isinstance(item[0], int) and not isinstance(item[0], bool)
                and self._valid_text(item[1], 256, required=True)
                and self._valid_text(item[2], 1024, required=True)
                and self._valid_text(item[3], 4096)
            ):
                raise ReviewError("form nonce state is invalid", "500 Internal Server Error")
        return items

    def _write_locked(self, items: dict[str, list]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = (json.dumps({"version": 1, "items": items}, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        if len(payload) > MAX_STATE_BYTES:
            raise ReviewError("form nonce state is too large", "500 Internal Server Error")
        temporary = self.path.with_name(f".{self.path.name}.{secrets.token_hex(8)}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = None
        try:
            descriptor = os.open(temporary, flags, 0o600)
            remaining = memoryview(payload)
            while remaining:
                try:
                    written = os.write(descriptor, remaining)
                except InterruptedError:
                    continue
                if written <= 0:
                    raise ReviewError("form nonce state write failed", "500 Internal Server Error")
                remaining = remaining[written:]
            os.fchmod(descriptor, 0o600)
            os.fsync(descriptor)
            os.close(descriptor)
            descriptor = None
            os.replace(temporary, self.path)
            parent = os.open(self.path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        except ReviewError:
            raise
        except OSError as exc:
            raise ReviewError("form nonce state write failed", "500 Internal Server Error") from exc
        finally:
            if descriptor is not None:
                os.close(descriptor)
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass

    @staticmethod
    def _prune(items: dict[str, list], now: int) -> bool:
        expired = [nonce for nonce, item in items.items() if item[0] <= now]
        for nonce in expired:
            del items[nonce]
        return bool(expired)

    def issue(self, session_id: str, rough_path: str, expires: int, snapshot_root: str = "") -> str:
        if not self._valid_text(session_id, 256, required=True) or not self._valid_text(rough_path, 1024, required=True):
            raise ValueError("invalid form nonce binding")
        if not self._valid_text(snapshot_root, 4096) or not isinstance(expires, int) or isinstance(expires, bool):
            raise ValueError("invalid form nonce metadata")
        now = int(self._clock())
        with queue_lock(self.path):
            items = self._read_locked()
            self._prune(items, now)
            nonce = secrets.token_urlsafe(32)
            while nonce in items:
                nonce = secrets.token_urlsafe(32)
            items[nonce] = [expires, session_id, rough_path, snapshot_root]
            while len(items) > self._max_items:
                del items[min(items, key=lambda key: items[key][0])]
            self._write_locked(items)
        return nonce

    def consume(self, nonce: str, session_id: str, rough_path: str) -> str | None:
        now = int(self._clock())
        with queue_lock(self.path):
            items = self._read_locked()
            item = items.pop(nonce, None)
            changed = self._prune(items, now) or item is not None
            if changed:
                self._write_locked(items)
        return (item[3] if
            item and item[0] > now
            and secrets.compare_digest(item[1].encode("utf-8"), session_id.encode("utf-8"))
            and secrets.compare_digest(item[2].encode("utf-8"), rough_path.encode("utf-8"))
        else None)

    def peek(self, nonce: str, session_id: str, rough_path: str) -> str | None:
        now = int(self._clock())
        with queue_lock(self.path):
            items = self._read_locked()
            changed = self._prune(items, now)
            item = items.get(nonce)
            if changed:
                self._write_locked(items)
        return (item[3] if
            item and item[0] > now
            and secrets.compare_digest(item[1].encode("utf-8"), session_id.encode("utf-8"))
            and secrets.compare_digest(item[2].encode("utf-8"), rough_path.encode("utf-8"))
        else None)

    def invalidate(self, nonce: str) -> None:
        with queue_lock(self.path):
            items = self._read_locked()
            if items.pop(nonce, None) is not None:
                self._write_locked(items)
