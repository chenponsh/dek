from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

INDEX_VERSION = 4
BUILDER_VERSION = "5"
WIKILINK_RE = re.compile(r"!?\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
SEGMENT_RE = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+", re.IGNORECASE)
TITLE_TOKEN_WEIGHT = 6
CATEGORY_TOKEN_WEIGHT = 3
CONTENT_TOKEN_WEIGHT = 1
TITLE_PHRASE_BONUS = 10
CATEGORY_PHRASE_BONUS = 5


def _frontmatter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    fields: dict[str, str] = {}
    for line in text[4:end].splitlines():
        if ":" not in line or line[:1].isspace():
            continue
        key, value = line.split(":", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            # A YAML double-quoted value: decode \n, \" and friends instead of showing them.
            try:
                fields[key.strip()] = json.loads(value)
                continue
            except ValueError:
                pass
        fields[key.strip()] = value.strip('"\'')
    return fields, text[end + 5 :]


def _safe_markdown_files(root: Path) -> Iterable[Path]:
    root = root.resolve(strict=True)
    for path in sorted(root.rglob("*.md")):
        if path.is_symlink():
            continue
        resolved = path.resolve(strict=True)
        if resolved.is_relative_to(root) and resolved.is_file():
            yield resolved


def _is_excluded_path(path: Path) -> bool:
    return any("排除" in part for part in path.parts)


def _input_digest(vault: Path, roots: Iterable[Path]) -> str:
    manifest = hashlib.sha256()
    for root in roots:
        if not root.exists():
            continue
        for path in _safe_markdown_files(root):
            if _is_excluded_path(path.relative_to(root)):
                continue
            relative = path.relative_to(vault).as_posix().encode("utf-8")
            content_digest = hashlib.sha256(path.read_bytes()).hexdigest().encode("ascii")
            manifest.update(relative + b"\0" + content_digest + b"\n")
    return manifest.hexdigest()


def _git_last_updates(vault: Path) -> dict[str, str]:
    """Return the last committed timestamp for each formal wiki path."""
    completed = subprocess.run(
        [
            "git",
            "-c",
            "core.quotePath=false",
            "log",
            "--format=@@%cI",
            "--name-only",
            "--",
            "wiki",
        ],
        cwd=vault,
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        return {}
    current = ""
    result: dict[str, str] = {}
    for line in completed.stdout.splitlines():
        if line.startswith("@@"):
            current = line[2:].strip()
        elif line and current and line not in result:
            result[line] = current
    return result


def _load_git_updates(vault: Path, manifest: Path | None) -> dict[str, str]:
    """Load builder-derived Git timestamps, or query Git for local builds.

    Production builds run from an approved ``git archive`` without a ``.git``
    directory.  The isolated builder therefore derives this small manifest
    from the approval-bound clone before extracting the archive.
    """
    if manifest is None:
        return _git_last_updates(vault)
    if manifest.is_symlink() or not manifest.is_file():
        raise ValueError("invalid Git update manifest")
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid Git update manifest") from exc
    if not isinstance(payload, dict):
        raise ValueError("invalid Git update manifest")
    result: dict[str, str] = {}
    for relative, timestamp in payload.items():
        if not isinstance(relative, str) or not isinstance(timestamp, str):
            raise ValueError("invalid Git update manifest entry")
        path = Path(relative)
        if (
            path.is_absolute()
            or ".." in path.parts
            or len(path.parts) < 2
            or path.parts[0] != "wiki"
            or path.suffix != ".md"
        ):
            raise ValueError("invalid Git update manifest path")
        try:
            parsed = datetime.fromisoformat(timestamp)
        except ValueError as exc:
            raise ValueError("invalid Git update manifest timestamp") from exc
        if parsed.tzinfo is None:
            raise ValueError("Git update manifest timestamp lacks timezone")
        result[path.as_posix()] = timestamp
    return result


def _tokens(text: str) -> Counter[str]:
    normalized = unicodedata.normalize("NFKC", text).lower()
    result: list[str] = []
    for segment in SEGMENT_RE.findall(normalized):
        if all("\u3400" <= char <= "\u9fff" for char in segment):
            result.extend(segment)
            result.extend(segment[i : i + 2] for i in range(len(segment) - 1))
        else:
            result.append(segment)
    return Counter(result)


def _contains_complete_phrase(text: str, phrase: str) -> bool:
    normalized_phrase = unicodedata.normalize("NFKC", phrase).lower()
    phrase_segments = SEGMENT_RE.findall(normalized_phrase)
    if len(phrase_segments) != 1 or phrase_segments[0] != normalized_phrase:
        return False
    normalized_text = unicodedata.normalize("NFKC", text).lower()
    return any(normalized_phrase in segment for segment in SEGMENT_RE.findall(normalized_text))


def _token_coverage(wanted: Counter[str], observed: Counter[str]) -> int:
    return sum(1 for token in wanted if observed[token])


def _is_tag_page(path: str) -> bool:
    note_path = Path(path)
    return note_path.stem == note_path.parent.name


def _source_catalog(source_root: Path) -> dict[str, dict[str, str]]:
    catalog: dict[str, dict[str, str]] = {}
    stems: dict[str, str] = {}
    if not source_root.exists():
        return catalog
    for path in _safe_markdown_files(source_root):
        if _is_excluded_path(path.relative_to(source_root)):
            continue
        relative = path.relative_to(source_root).with_suffix("").as_posix()
        if path.stem in stems and stems[path.stem] != relative:
            raise ValueError(f"ambiguous source stem: {path.stem}")
        stems[path.stem] = relative
        text = path.read_text(encoding="utf-8-sig")
        fields, _ = _frontmatter(text)
        # Source notes in this vault historically use ``url`` while some
        # newer/fixture notes use the more explicit ``source_url``. Both are
        # authoritative source-note metadata and resolve identically.
        url = fields.get("source_url") or fields.get("url", "")
        parsed = urlsplit(url)
        if (
            url != url.strip()
            or any(char.isspace() for char in url)
            or parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            continue
        metadata = {
            "url": url,
            "name": fields.get("source_name") or fields.get("article_title") or fields.get("entity", ""),
            "type": fields.get("source_type", ""),
        }
        catalog[relative] = metadata
        catalog[path.stem] = metadata
    return catalog


def _article_url(fields: dict[str, str]) -> str:
    """The official page of this very question/article (`source_url` in the entry's own
    frontmatter). Only a plain http(s) address without blanks is accepted."""
    url = fields.get("source_url", "")
    parsed = urlsplit(url)
    if not url or len(url) > 2000 or any(char.isspace() for char in url) or parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return url


def _source_evidence(
    text: str, fields: dict[str, str], catalog: dict[str, dict[str, str]]
) -> tuple[list[str], str, list[str], list[str]]:
    urls: set[str] = set()
    names: set[str] = set()
    types: set[str] = set()
    # A bare wikilink is authoritative only inside the frontmatter ``source``
    # field. In the body it may be an ordinary wiki reference whose stem just
    # happens to match a source note, so body mappings must be path-qualified.
    field_targets = WIKILINK_RE.findall(fields.get("source", ""))
    body_targets = [
        target for target in WIKILINK_RE.findall(text) if target.startswith("source/")
    ]
    source_targets: list[str] = []
    for target in (*field_targets, *body_targets):
        key = target.removeprefix("source/").removesuffix(".md")
        if key in catalog:
            source_targets.append(target)
            metadata = catalog[key]
            urls.add(metadata["url"])
            if metadata["name"]:
                names.add(metadata["name"])
            if metadata["type"]:
                types.add(metadata["type"])
    # Preserve the source label recorded on the approved entry even when no
    # public URL can be verified. Prefer curated source-note metadata when it
    # exists; otherwise expose a readable label, never an internal path.
    if not names and fields.get("source"):
        raw_source = fields["source"].strip()
        if field_targets:
            for target in field_targets:
                label = Path(target.removeprefix("source/").removesuffix(".md")).name
                if label:
                    names.add(label)
        elif raw_source:
            names.add(raw_source)
    if urls:
        status = "verified"
    elif fields.get("source") or body_targets:
        status = "unknown"
    else:
        status = "none"
    return sorted(urls), status, sorted(names), sorted(types)


def build_index(vault: Path, output: Path, *, git_updates_manifest: Path | None = None) -> dict[str, Any]:
    vault = vault.resolve(strict=True)
    wiki_root = (vault / "wiki").resolve(strict=True)
    source_root = vault / "source"
    catalog = _source_catalog(source_root)
    git_updates = _load_git_updates(vault, git_updates_manifest)
    docs: list[dict[str, Any]] = []
    for path in _safe_markdown_files(wiki_root):
        if _is_excluded_path(path.relative_to(wiki_root)):
            continue
        raw = path.read_text(encoding="utf-8-sig")
        fields, body = _frontmatter(raw)
        relative = path.relative_to(vault).as_posix()
        title = fields.get("question") or path.stem
        publication_date = fields.get("date", "")
        try:
            date.fromisoformat(publication_date)
        except ValueError:
            publication_date = ""
        source_urls, source_status, source_names, source_types = _source_evidence(body, fields, catalog)
        article_url = _article_url(fields)
        if article_url and source_status != "verified":
            source_status = "verified"        # the entry names its own official page
        docs.append(
            {
                "id": hashlib.sha256(relative.encode()).hexdigest()[:24],
                "path": relative,
                "title": title,
                "content": body.strip(),
                "article_url": article_url,
                "source_urls": source_urls,
                "source_names": source_names,
                "source_types": source_types,
                "source_status": source_status,
                "publication_date": publication_date or None,
                "updated_at": git_updates.get(relative),
            }
        )
    payload = {
        "version": INDEX_VERSION,
        "metadata": {
            "builder_version": BUILDER_VERSION,
            "builder_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "input_sha256": _input_digest(vault, (wiki_root, source_root)),
            "document_count": len(docs),
            "git_update_count": sum(document["updated_at"] is not None for document in docs),
        },
        "documents": docs,
    }
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".index-", dir=output.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, output)
        os.chmod(output, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise
    return payload


_SHORT_TITLE_CHARS = 50


def _short_title(title: str) -> tuple[str, int]:
    """A one-line label for lists: the first line cut to _SHORT_TITLE_CHARS, and how many
    lines (numbered questions) the full title holds."""
    lines = [line.strip() for line in title.split("\n") if line.strip()] or [title.strip()]
    first = lines[0]
    if len(first) > _SHORT_TITLE_CHARS:
        first = first[:_SHORT_TITLE_CHARS].rstrip() + "…"
    if len(lines) > 1:
        first += f"（共 {len(lines)} 项）"
    return first, len(lines)


def _source_line(doc: dict[str, Any]) -> str:
    """The finished "来源：" line for one item, so the answer never depends on the model picking the
    right address: the item's own official page, else the source's column page (marked as such),
    else a plain statement that no link is known. Never a knowledge-base address."""
    names = "、".join(doc.get("source_names") or [])
    article = doc.get("article_url") or ""
    urls = doc.get("source_urls") or []
    if article:
        note, url = names, article
    elif urls and doc.get("source_status") == "verified":
        note, url = "；".join(part for part in (names, "栏目页，非具体文章") if part), urls[0]
    else:
        return f"来源：{names}" if names else "来源：/"
    return f"来源：{url}" + (f"（{note}）" if note else "")


def _list_text(items: list[dict[str, Any]], total: int) -> str:
    """The list of an answer, finished: number, entry number, category, short title, source line,
    and the closing count."""
    lines = []
    for number, item in enumerate(items, start=1):
        label = " · ".join(part for part in (item.get("entry_no"), item.get("category"), item["short_title"]) if part)
        lines.append(f"{number}. {label}\n{item['source_line']}")
    closing = f"共 {total} 条（仅统计已审核发布的内容）"
    if total > len(items):
        closing += f"，以上只列出前 {len(items)} 条"
    lines.append(closing)
    return "\n".join(lines)


def _entry_extras(doc: dict[str, Any]) -> dict[str, Any]:
    """Fields derived from the path and title, so an older index gets them too."""
    path = doc["path"]
    parts = Path(path).parts
    short, count = _short_title(doc["title"])
    stem = Path(path).stem
    return {
        "entry_no": stem if re.fullmatch(r"\d+-\d+", stem) else "",
        "category": " / ".join(re.sub(r"^\d+_", "", part) for part in parts[1:-1]),
        "short_title": short,
        "question_count": count,
        "source_line": _source_line(doc),
    }


def _dedupe_documents(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same question with the same answer and date, filed under two source columns,
    is one item: keep the first and gather the sources of the others onto it."""
    kept: dict[tuple[str, str, str], dict[str, Any]] = {}
    result: list[dict[str, Any]] = []
    for doc in docs:
        key = (
            re.sub(r"\s+", "", doc["title"]), re.sub(r"\s+", "", doc.get("content", "")),
            str(doc.get("publication_date") or ""),
        )
        first = kept.get(key)
        if first is None:
            kept[key] = doc
            result.append(doc)
            continue
        for field in ("source_urls", "source_names", "source_types"):
            first[field] = sorted({*first.get(field, []), *doc.get(field, [])})
        first["article_url"] = first.get("article_url") or doc.get("article_url", "")
        if doc.get("source_status") == "verified":
            first["source_status"] = "verified"
    return result


class KnowledgeBase:
    def __init__(self, index_path: Path):
        self._load(json.loads(index_path.read_text(encoding="utf-8")))

    @classmethod
    def from_bytes(cls, raw: bytes) -> "KnowledgeBase":
        instance = cls.__new__(cls)
        instance._load(json.loads(raw.decode("utf-8")))
        return instance

    def _load(self, data: dict) -> None:
        version = data.get("version")
        if version not in {2, 3, INDEX_VERSION}:
            raise ValueError("unsupported index version")
        if version in {2, 3}:
            for doc in data["documents"]:
                doc["source_urls"] = doc.pop("official_urls", [])
                doc.setdefault("source_names", [])
                doc.setdefault("source_types", [])
        for doc in data["documents"]:
            doc.setdefault("article_url", "")
            doc["title"] = doc["title"].replace("\\n", "\n")     # indexes built before the parser decoded escapes
        self._documents = {doc["id"]: doc for doc in _dedupe_documents(data["documents"])}

    def dek_kb_search(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        query = query.strip()
        if not query or len(query) > 500:
            return []
        wanted = _tokens(query)
        required = {token for token in wanted if len(token) >= 2}
        if not required:
            return []
        scored = []
        for doc in self._documents.values():
            if _is_tag_page(doc["path"]):
                continue
            title_tokens = _tokens(doc["title"])
            category_text = "\n".join(Path(doc["path"]).parent.parts)
            category_tokens = _tokens(category_text)
            content_tokens = _tokens(doc["content"])
            if not any(
                title_tokens[token] or category_tokens[token] or content_tokens[token]
                for token in required
            ):
                continue
            score = (
                TITLE_TOKEN_WEIGHT * _token_coverage(wanted, title_tokens)
                + CATEGORY_TOKEN_WEIGHT * _token_coverage(wanted, category_tokens)
                + CONTENT_TOKEN_WEIGHT * _token_coverage(wanted, content_tokens)
            )
            if _contains_complete_phrase(doc["title"], query):
                score += TITLE_PHRASE_BONUS
            if any(
                _contains_complete_phrase(part, query)
                for part in Path(doc["path"]).parent.parts
            ):
                score += CATEGORY_PHRASE_BONUS
            if score:
                scored.append((score, doc["path"], doc))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [
            {
                "id": doc["id"],
                "title": doc["title"],
                "path": doc["path"],
                "article_url": doc.get("article_url", ""),
                "source_urls": doc["source_urls"],
                "source_names": doc["source_names"],
                "source_types": doc["source_types"],
                **_entry_extras(doc),
                "score": score,
            }
            for score, _, doc in scored[: max(1, min(limit, 10))]
        ]

    def dek_kb_get(self, document_id: str) -> dict[str, Any] | None:
        doc = self._documents.get(document_id)
        return {**doc, **_entry_extras(doc)} if doc else None

    def dek_kb_recent(
        self, days: int = 7, as_of: str | None = None, limit: int = 20,
        since: str | None = None, until: str | None = None, latest: bool = False,
    ) -> dict[str, Any]:
        """A recent date window, an exact range, or the latest publication date with content."""
        publication_dates: set[str] = set()
        update_dates: set[str] = set()
        for doc in self._documents.values():
            for field, target in (
                ("publication_date", publication_dates),
                ("updated_at", update_dates),
            ):
                value = doc.get(field)
                if not value:
                    continue
                try:
                    observed = date.fromisoformat(value[:10])
                except (TypeError, ValueError):
                    continue
                target.add(observed.isoformat())
        latest_publication_date = max(publication_dates, default="")
        latest_knowledge_base_update_date = max(update_dates, default="")

        if latest:
            end = date.fromisoformat(latest_publication_date) if latest_publication_date else (
                date.fromisoformat(as_of) if as_of else datetime.now().astimezone().date()
            )
            start = end
            days = 1
        elif since or until:
            end = date.fromisoformat(until) if until else (date.fromisoformat(as_of) if as_of else datetime.now().astimezone().date())
            start = date.fromisoformat(since) if since else date.min
            days = (end - start).days + 1 if since else None
        else:
            end = date.fromisoformat(as_of) if as_of else datetime.now().astimezone().date()
            start = end - timedelta(days=days - 1)

        def in_window(value: str | None) -> bool:
            if not value:
                return False
            try:
                observed = date.fromisoformat(value[:10])
            except ValueError:
                return False
            return start <= observed <= end

        updates = [doc for doc in self._documents.values() if in_window(doc.get("updated_at"))]
        publications = [
            doc for doc in self._documents.values() if in_window(doc.get("publication_date"))
        ]
        updates.sort(key=lambda doc: (doc.get("updated_at") or "", doc["path"]), reverse=True)
        publications.sort(
            key=lambda doc: (doc.get("publication_date") or "", doc["path"]), reverse=True
        )

        def summary(doc: dict[str, Any]) -> dict[str, Any]:
            return {
                "id": doc["id"],
                "title": doc["title"],
                "path": doc["path"],
                "publication_date": doc.get("publication_date"),
                "updated_at": doc.get("updated_at"),
                "article_url": doc.get("article_url", ""),
                "source_urls": list(doc.get("source_urls") or []),
                "source_names": list(doc.get("source_names") or []),
                "source_types": list(doc.get("source_types") or []),
                "source_status": doc.get("source_status", "unknown"),
                **_entry_extras(doc),
            }

        return {
            "as_of": end.isoformat(),
            "window_start": "" if start == date.min else start.isoformat(),
            "days": days,
            "query_mode": "latest_publication_date" if latest else "date_range",
            "latest_publication_date": latest_publication_date,
            "latest_knowledge_base_update_date": latest_knowledge_base_update_date,
            "knowledge_base_update_count": len(updates),
            "publication_count": len(publications),
            "knowledge_base_updates": [summary(doc) for doc in updates[:limit]],
            "recent_publications": [summary(doc) for doc in publications[:limit]],
            "publications_text": _list_text([summary(doc) for doc in publications[:limit]], len(publications)),
            "definitions": {
                "knowledge_base_updates": "正式 wiki 笔记的 Git 最后提交日期位于时间窗口内",
                "recent_publications": "正式 wiki 笔记 frontmatter 的来源发布日期位于时间窗口内",
            },
        }
