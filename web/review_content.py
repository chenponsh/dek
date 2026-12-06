"""Content parsing and wiki-target suggestions for review drafts."""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

import yaml

from .review_records import ReviewError, WIKI_PREFIX, validate_relative_path
from .suggest import suggest_folders


def _frontmatter(text: str) -> dict:
    match = re.match(r"\A---\s*\n(.*?)\n---(?:\s*\n|\Z)", text, re.S)
    if not match:
        raise ReviewError("rough has no YAML frontmatter", "409 Conflict")
    try:
        value = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise ReviewError("rough has invalid YAML frontmatter", "409 Conflict") from exc
    if not isinstance(value, dict):
        raise ReviewError("rough frontmatter is not an object", "409 Conflict")
    return value


def default_wiki_path(value: object) -> str:
    """Suggest the wiki note path a rough targets, or '' when it is unusable."""
    if not isinstance(value, str):
        return ""
    raw = value.strip().strip('"').strip("'").strip()
    if raw.startswith("[[") and raw.endswith("]]"):
        raw = raw[2:-2].strip()
    if not raw:
        return ""
    if not raw.endswith(".md"):
        raw += ".md"
    try:
        validate_relative_path(raw, WIKI_PREFIX)
    except ReviewError:
        return ""
    return raw


def wiki_folder_candidates(root: Path, taken: frozenset[str] | set[str] = frozenset()) -> list[tuple[str, str]]:
    """Return each numbered wiki folder and its next available note path."""
    wiki_root = root / "wiki"
    if not wiki_root.is_dir():
        return []
    groups: dict[str, dict[str, tuple[int, int]]] = {}
    for path in sorted(wiki_root.rglob("*.md")):
        stem = path.stem
        if "-" not in stem:
            continue
        prefix, _, number = stem.rpartition("-")
        if not number.isdigit():
            continue
        folder = path.parent.relative_to(root).as_posix()
        bucket = groups.setdefault(folder, {})
        value = int(number)
        current = bucket.get(prefix)
        if current is None or value > current[0]:
            bucket[prefix] = (value, len(number))
    candidates = []
    for folder in sorted(groups):
        prefix, (max_number, width) = max(groups[folder].items(), key=lambda item: item[1][0])
        label = folder[len("wiki/"):] if folder.startswith("wiki/") else folder
        number = max_number + 1
        while f"{folder}/{prefix}-{number:0{width}d}.md" in taken:
            number += 1
        candidates.append((label, f"{folder}/{prefix}-{number:0{width}d}.md"))
    return candidates


def suggest_wiki_paths(root: Path, content: str, candidates: list[tuple[str, str]] | None = None, limit: int = 3, preferred: str = "") -> list[tuple[str, str]]:
    """Return the most similar existing folders and their next note paths."""
    question, answer, _ = _rough_row(content)
    if not question and not answer:
        return []
    next_path = {f"wiki/{label}": path for label, path in (candidates if candidates is not None else wiki_folder_candidates(root))}
    folders = suggest_folders(root, question, answer, limit)
    if preferred in next_path:
        folders = [preferred] + [folder for folder in folders if folder != preferred]
        limit += 1
    return [(folder[len("wiki/"):], next_path[folder]) for folder in folders[:limit] if folder in next_path]


def _yaml_scalar(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return '"%s"' % escaped


def _table_cells(line: str) -> list[str]:
    inner = line.strip().strip("|")
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", inner)]


def _rough_row(content: str) -> tuple[str, str, str]:
    """Return the first (question, answer, date) row of the rough Q&A table."""
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or set(stripped) <= set("|-: "):
            continue
        cells = _table_cells(stripped)
        if len(cells) < 3 or cells[0] in {"问题", "解答"}:
            continue
        return tuple(_cell_text(cell) for cell in cells[:3])  # type: ignore[return-value]
    return "", "", ""


def _cell_text(value: str) -> str:
    return value.replace("<br>", "\n").replace("\\|", "|").strip()


def candidate_draft(content: str, wiki_path: str) -> str:
    """Build an editable wiki-note draft for the reviewer from a rough note."""
    meta = _frontmatter(content)
    question, answer, published = _rough_row(content)
    if not question:
        question = str(meta.get("question") or "").strip()
    if not published:
        published = str(meta.get("published_date") or meta.get("date") or "").strip()
    source = str(meta.get("source") or "").strip()
    tag_pages = [str(item).strip() for item in (meta.get("recommended_tags") or []) if str(item).strip()]
    segments = PurePosixPath(wiki_path).parts[1:-1] if wiki_path else ()
    tags = ["/".join(segments[:index + 1]) for index in range(len(segments))]
    if not tag_pages:
        tag_pages = ['"[[%s]]"' % tag.split("/")[-1] for tag in tags]
    stem = PurePosixPath(wiki_path).stem if wiki_path else ""
    number = stem.rsplit("-", 1)[-1] if "-" in stem else ""
    lines = ["---", "no: %s" % (number.lstrip("0") or number or ""), "date: %s" % published, "question: %s" % _yaml_scalar(question)]
    lines.append("source: %s" % _yaml_scalar(source) if source else "source:")
    source_url = str(meta.get("source_url") or "").strip()
    if re.fullmatch(r"https?://[^\s\"]+", source_url):
        lines.append('source_url: "%s"' % source_url)
    lines.append("tag_pages:")
    lines.extend("  - %s" % page if page.startswith('"') else "  - %s" % _yaml_scalar(page) for page in tag_pages)
    lines.append("tags:")
    lines.extend('  - "%s"' % tag for tag in tags)
    lines.extend(["---", "", answer, ""])
    return "\n".join(lines)
