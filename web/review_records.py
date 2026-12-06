"""Append-only review records, locking, and signature validation."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
from contextlib import contextmanager, nullcontext
from pathlib import Path, PurePosixPath

from deploy.release_bundle import APPROVAL_ID_PATTERN


HASH_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
ROUGH_PREFIX = PurePosixPath("ingestion/rough")
WIKI_PREFIX = PurePosixPath("wiki")
MAX_DECISION_BYTES = 1_048_576


class ReviewError(RuntimeError):
    def __init__(self, message: str, status: str = "400 Bad Request"):
        super().__init__(message)
        self.status = status


def validate_relative_path(raw: str, prefix: PurePosixPath) -> PurePosixPath:
    if not isinstance(raw, str) or not raw or "\\" in raw or "\x00" in raw:
        raise ReviewError("invalid path")
    path = PurePosixPath(raw)
    if path.is_absolute() or path.suffix.lower() != ".md" or ".." in path.parts or "." in path.parts:
        raise ReviewError("invalid path")
    if path == prefix or prefix not in path.parents:
        raise ReviewError("path outside allowed area")
    return path


def decision_mac(record: dict, key: bytes) -> str:
    payload = {name: value for name, value in record.items() if name != "decision_mac"}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "hmac-sha256:" + hmac.new(key, b"dek-review-decision-v1\0" + canonical, hashlib.sha256).hexdigest()


def verify_decision_mac(record: dict, key: bytes) -> bool:
    supplied = record.get("decision_mac")
    return isinstance(supplied, str) and hmac.compare_digest(supplied, decision_mac(record, key))


def decision_subject(record: dict) -> str:
    """The object whose latest signed decision supersedes earlier ones."""
    if record.get("action") in {"move", "cancel_move"}:
        value = record.get("source_wiki_path")
        return "wiki:" + value if isinstance(value, str) else ""
    value = record.get("rough_path")
    return "rough:" + value if isinstance(value, str) else ""


def validate_decision(record: object, key: bytes) -> dict:
    """Validate the complete, MAC-bound publisher authorization record."""
    v2_fields={"schema_version","record_type","decision_id","created_at","reviewer_digest","action","rough_path","rough_sha256","rough_version","wiki_path","candidate_markdown","comment","snapshot_commit","snapshot_tree","snapshot_bundle_sha256","decision_mac"}
    approve_v3_fields=v2_fields|{"category_page_path","category_page_markdown"}
    move_v3_fields={"schema_version","record_type","decision_id","created_at","reviewer_digest","action",
                    "source_wiki_path","source_wiki_sha256","wiki_path","candidate_markdown",
                    "category_page_path","category_page_markdown","comment","snapshot_commit","snapshot_tree",
                    "snapshot_bundle_sha256","decision_mac"}
    if not isinstance(record,dict) or record.get("record_type")!="decision":
        raise ReviewError("decision schema invalid")
    schema=record.get("schema_version"); action=record.get("action")
    if ((schema==2 and set(record)!=v2_fields)
            or (schema==3 and action=="approve" and set(record)!=approve_v3_fields)
            or (schema==3 and action in {"move","cancel_move"} and set(record)!=move_v3_fields)
            or schema not in {2,3} or action not in {"approve","reject","return","move","cancel_move"}
            or (schema==3 and action not in {"approve","move","cancel_move"})
            or not isinstance(record.get("decision_id"), str) or not APPROVAL_ID_PATTERN.fullmatch(record["decision_id"])):
        raise ReviewError("decision schema invalid")
    if not re.fullmatch(r"[0-9a-f]{40,64}",str(record.get("snapshot_commit",""))) or not re.fullmatch(r"[0-9a-f]{40,64}",str(record.get("snapshot_tree",""))) or not re.fullmatch(r"[0-9a-f]{64}",str(record.get("snapshot_bundle_sha256",""))):
        raise ReviewError("decision schema invalid")
    if action in {"move","cancel_move"}:
        validate_relative_path(record["source_wiki_path"],WIKI_PREFIX)
        validate_relative_path(record["wiki_path"],WIKI_PREFIX)
        if not HASH_PATTERN.fullmatch(str(record.get("source_wiki_sha256",""))):
            raise ReviewError("decision schema invalid")
    else:
        validate_relative_path(record["rough_path"],ROUGH_PREFIX)
        if action=="approve": validate_relative_path(record["wiki_path"],WIKI_PREFIX)
    if schema==3:
        category_path=record.get("category_page_path"); category_markdown=record.get("category_page_markdown")
        if not isinstance(category_path,str) or not isinstance(category_markdown,str) or bool(category_path)!=bool(category_markdown):
            raise ReviewError("decision schema invalid")
        if category_path: validate_relative_path(category_path,WIKI_PREFIX)
    if not verify_decision_mac(record,key): raise ReviewError("decision MAC invalid","403 Forbidden")
    return dict(record)


@contextmanager
def queue_lock(queue_path: Path, *, read_only: bool = False):
    import fcntl
    lock_path = queue_path.with_name(queue_path.name + ".lock")
    parent_existed = lock_path.parent.exists()
    if not read_only: lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not parent_existed:
        descriptor = os.open(lock_path.parent.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try: os.fsync(descriptor)
        finally: os.close(descriptor)
    if lock_path.is_symlink(): raise ReviewError("queue lock cannot be a symlink", "500 Internal Server Error")
    flags = os.O_RDONLY if read_only else os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"): flags |= os.O_NOFOLLOW
    try: descriptor = os.open(lock_path, flags, 0o660)
    except OSError as exc: raise ReviewError("queue lock unavailable", "500 Internal Server Error") from exc
    try:
        details=os.fstat(descriptor)
        if not stat.S_ISREG(details.st_mode) or details.st_nlink!=1:
            raise ReviewError("queue lock is unsafe", "500 Internal Server Error")
        if not read_only: os.fchmod(descriptor, 0o660)
        fcntl.flock(descriptor, fcntl.LOCK_EX); yield
    finally: os.close(descriptor)


def append_record(path: Path, record: dict, *, already_locked: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (nullcontext() if already_locked else queue_lock(path)):
        if path.exists() and path.is_symlink(): raise ReviewError("queue cannot be a symlink", "500 Internal Server Error")
        created = not path.exists(); flags = os.O_APPEND | os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"): flags |= os.O_NOFOLLOW
        try: descriptor = os.open(path, flags, 0o660)
        except OSError as exc: raise ReviewError("queue unavailable", "500 Internal Server Error") from exc
        try:
            os.fchmod(descriptor, 0o660)
            payload = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
            if len(payload) > MAX_DECISION_BYTES: raise ReviewError("queue record exceeds decision limit", "413 Payload Too Large")
            def write_all(value: bytes) -> None:
                remaining = memoryview(value)
                while remaining:
                    try: written = os.write(descriptor, remaining)
                    except InterruptedError: continue
                    if written <= 0: raise ReviewError("queue write failed", "500 Internal Server Error")
                    remaining = remaining[written:]
            size = os.fstat(descriptor).st_size
            if size and os.pread(descriptor, 1, size - 1) != b"\n": write_all(b"\n")
            write_all(payload); os.fsync(descriptor)
        finally: os.close(descriptor)
        if created:
            parent = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try: os.fsync(parent)
            finally: os.close(parent)


def iter_valid_decisions(path: Path, key: bytes, *, quarantine_dir: Path | None = None, on_corrupt=None):
    """Yield MAC-valid decisions and durably quarantine every corrupt line."""
    def quarantine(raw: bytes, line_number: int, reason: str) -> None:
        if quarantine_dir is None: return
        import base64
        directory=Path(quarantine_dir); directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        digest=hashlib.sha256(raw).hexdigest(); target=directory/(f"{line_number:020d}-{digest}.json")
        if not target.exists():
            record={"status":"failed","error_type":"CorruptQueueRecord","line":line_number,"reason":reason,
                    "sha256":digest,"raw_base64":base64.b64encode(raw).decode("ascii")}
            temporary=target.with_name("."+target.name+".tmp")
            with temporary.open("w",encoding="utf-8") as handle:
                json.dump(record,handle,sort_keys=True,separators=(",",":")); handle.write("\n"); handle.flush(); os.fsync(handle.fileno())
            os.chmod(temporary,0o600); os.replace(temporary,target)
            parent=os.open(directory,os.O_RDONLY|getattr(os,"O_DIRECTORY",0))
            try: os.fsync(parent)
            finally: os.close(parent)
        if on_corrupt is not None: on_corrupt({"status":"failed","error_type":"CorruptQueueRecord","line":line_number,"reason":reason,"sha256":digest})
    try:
        with path.open("rb") as handle:
            for line_number,raw in enumerate(handle,1):
                reason=None
                if len(raw) > MAX_DECISION_BYTES: reason="oversized"
                elif not raw.endswith(b"\n"): reason="truncated"
                else:
                    try:
                        value=json.loads(raw.decode("utf-8"))
                        if not isinstance(value,dict) or value.get("record_type")!="decision": reason="invalid-record"
                        else:
                            supplied=value.get("decision_mac")
                            if not isinstance(supplied,str) or not hmac.compare_digest(supplied,decision_mac(value,key)): reason="invalid-mac"
                            else: yield value; continue
                    except UnicodeDecodeError: reason="invalid-utf8"
                    except (json.JSONDecodeError,ValueError,TypeError): reason="invalid-json"
                quarantine(raw,line_number,reason or "invalid")
    except FileNotFoundError: return
