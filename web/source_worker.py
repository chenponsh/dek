"""Idempotent background processing for source-onboarding requests."""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Callable

from .source_probe import analyze_source
from .source_requests import SourceRequestError, SourceRequestStore


ANALYSIS_VERSION = "generic-public-html-v1"
TECHNICAL_FEEDBACK = frozenset({"missing", "pagination", "other"})


def _grouped(store: SourceRequestStore) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for event in store.events():
        grouped[event["request_id"]].append(event)
    return grouped


def process_pending(
    store: SourceRequestStore,
    worker_actor_digest: str,
    *,
    analyzer: Callable[..., list[dict[str, str]]] = analyze_source,
) -> dict[str, int]:
    """Process every request waiting for recognition, once.

    Confirmation never activates a source. Feedback gets one deterministic
    retry; if it cannot produce a changed preview, the request is handed to a
    technical maintainer instead of pretending the issue was fixed.
    """
    summary = {"previewed": 0, "technical": 0, "conflicts": 0}
    for request_id, events in _grouped(store).items():
        latest = events[-1]
        if latest["event"] not in {"created", "feedback"}:
            continue
        created = next(event for event in events if event["event"] == "created")
        issue = latest["data"].get("issue_code", "") if latest["event"] == "feedback" else ""
        if issue in TECHNICAL_FEEDBACK:
            try:
                store.needs_technical(request_id, "反馈需要新增或调整专用识别规则", worker_actor_digest)
                summary["technical"] += 1
            except SourceRequestError as error:
                if not error.status.startswith("409"):
                    raise
                summary["conflicts"] += 1
            continue
        previous = next((event for event in reversed(events[:-1]) if event["event"] == "preview_ready"), None)
        skip_urls = (
            [sample["source_url"] for sample in previous["data"]["samples"]]
            if issue == "irrelevant" and previous else []
        )
        try:
            samples = analyzer(created["data"]["url"], sample_limit=3, skip_urls=skip_urls)
            if previous and samples == previous["data"]["samples"]:
                store.needs_technical(request_id, "自动调整未改变预览，需要技术人员处理反馈", worker_actor_digest)
                summary["technical"] += 1
            else:
                suffix = f"-{issue}" if issue else ""
                store.add_preview(request_id, ANALYSIS_VERSION + suffix, samples, worker_actor_digest)
                summary["previewed"] += 1
        except SourceRequestError as error:
            try:
                store.needs_technical(request_id, f"自动识别未通过：{error}", worker_actor_digest)
                summary["technical"] += 1
            except SourceRequestError as conflict:
                if not conflict.status.startswith("409"):
                    raise
                summary["conflicts"] += 1
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=Path, required=True)
    parser.add_argument("--key-file", type=Path, required=True)
    args = parser.parse_args()
    key = args.key_file.read_bytes().strip()
    if len(key) < 16:
        raise SystemExit("source request key is invalid")
    actor = "hmac-sha256:" + hmac.new(key, b"source-probe-worker", hashlib.sha256).hexdigest()
    store = SourceRequestStore(args.requests, key, time.time)
    print(json.dumps(process_pending(store, actor), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
