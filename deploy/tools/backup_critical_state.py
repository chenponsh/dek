#!/usr/bin/python3
"""Create a root-only, integrity-bound backup of irreplaceable DEK state.

Secrets are deliberately excluded.  Git remains the authoritative backup for
the reviewed knowledge itself; this snapshot protects local decisions, labels,
chat history, the shared-document index and the current operational pointers.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


BACKUP_NAME = re.compile(r"^dek-state-\d{8}T\d{6}Z$")
ARCHIVE_NAME = re.compile(r"^(?:decisions|reviewer-labels)\.jsonl\.archive-[A-Za-z0-9_.+-]{1,80}$")


@dataclass(frozen=True)
class FileSpec:
    name: str
    source: Path
    lock: Path | None = None
    sqlite: bool = False


PRODUCTION_FILES = (
    FileSpec("review/decisions.jsonl", Path("/var/lib/dek-review/decisions/decisions.jsonl"), Path("/var/lib/dek-review/decisions/decisions.jsonl.lock")),
    FileSpec("review/reviewer-labels.jsonl", Path("/var/lib/dek-review/state/reviewer-labels.jsonl"), Path("/var/lib/dek-review/state/reviewer-labels.jsonl.lock")),
    FileSpec("review/repository.bundle", Path("/var/lib/dek-review/input/repository.bundle")),
    FileSpec("review/source-ingest-summary.json", Path("/var/lib/dek-review/input/source-ingest-summary.json")),
    FileSpec("web/chat-history.sqlite3", Path("/var/lib/dek-web/chat-history/history.sqlite3"), sqlite=True),
    FileSpec("web/shared-documents.json", Path("/var/lib/dek-web/user-documents/shared.json")),
    FileSpec("activate/active.json", Path("/var/lib/dek-activate/control/active.json")),
)


def archived_review_files(
    decisions: Path = Path("/var/lib/dek-review/decisions"),
    state: Path = Path("/var/lib/dek-review/state"),
) -> tuple[FileSpec, ...]:
    """Return immutable review-history archives without following links."""
    result = []
    for directory, prefix in ((decisions, "review/decision-archives"), (state, "review/label-archives")):
        if not directory.is_dir() or directory.is_symlink():
            raise RuntimeError(f"unsafe review archive directory: {directory}")
        for source in sorted(directory.iterdir()):
            if not ARCHIVE_NAME.fullmatch(source.name):
                continue
            _regular(source)
            result.append(FileSpec(f"{prefix}/{source.name}", source))
    return tuple(result)


def _regular(path: Path) -> os.stat_result:
    details = path.lstat()
    if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
        raise RuntimeError(f"unsafe backup source: {path}")
    return details


def _copy(spec: FileSpec, target: Path) -> None:
    _regular(spec.source)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if spec.sqlite:
        source = sqlite3.connect(f"file:{spec.source}?mode=ro", uri=True)
        destination = sqlite3.connect(target)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()
    elif spec.lock is not None:
        _regular(spec.lock)
        with spec.lock.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            _regular(spec.source)
            shutil.copyfile(spec.source, target)
    else:
        shutil.copyfile(spec.source, target)
    os.chmod(target, 0o600)


def _digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def verify(snapshot: Path) -> None:
    manifest_path = snapshot / "SHA256SUMS.json"
    _regular(manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not manifest:
        raise RuntimeError("invalid backup manifest")
    found = {
        path.relative_to(snapshot).as_posix()
        for path in snapshot.rglob("*")
        if path.is_file() and path.name != "SHA256SUMS.json"
    }
    if found != set(manifest):
        raise RuntimeError("backup inventory differs from manifest")
    for name, expected in manifest.items():
        path = snapshot / name
        _regular(path)
        if not isinstance(expected, str) or _digest(path) != expected:
            raise RuntimeError(f"backup digest mismatch: {name}")


def create_backup(destination: Path, specs=PRODUCTION_FILES, *, keep: int = 14, now: datetime | None = None) -> Path:
    if keep < 2:
        raise ValueError("backup retention must be at least two")
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(destination, 0o700)
    timestamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    final = destination / f"dek-state-{timestamp}"
    staging = destination / f".staging-{os.getpid()}"
    if final.exists() or staging.exists():
        raise RuntimeError("backup destination already exists")
    staging.mkdir(mode=0o700)
    try:
        for spec in specs:
            _copy(spec, staging / spec.name)
        metadata = {
            "created_at": (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(),
            "secrets_included": False,
            "schema_version": 2,
        }
        (staging / "metadata.json").write_text(json.dumps(metadata, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(staging / "metadata.json", 0o600)
        manifest = {
            path.relative_to(staging).as_posix(): _digest(path)
            for path in sorted(staging.rglob("*"))
            if path.is_file()
        }
        (staging / "SHA256SUMS.json").write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(staging / "SHA256SUMS.json", 0o600)
        verify(staging)
        os.replace(staging, final)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    snapshots = sorted(
        path for path in destination.iterdir()
        if path.is_dir() and not path.is_symlink() and BACKUP_NAME.fullmatch(path.name)
    )
    for expired in snapshots[:-keep]:
        shutil.rmtree(expired)
    return final


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--destination", type=Path, default=Path("/var/backups/dek-operational"))
    parser.add_argument("--keep", type=int, default=14)
    parser.add_argument("--verify", type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("critical-state backup must run as root")
    if args.verify:
        verify(args.verify)
        print(f"verified {args.verify}")
    else:
        print(create_backup(args.destination, specs=PRODUCTION_FILES + archived_review_files(), keep=args.keep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
