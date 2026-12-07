"""Network-confined preview extraction for proposed public data sources."""
from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from typing import Callable
from urllib.parse import urljoin, urlsplit

from .source_requests import SourceRequestError, normalize_source_url


MAX_HTML_BYTES = 2 * 1024 * 1024
DATE_PATTERN = re.compile(r"(?<!\d)(20\d{2})[-/.年](0?[1-9]|1[0-2])[-/.月](0?[1-9]|[12]\d|3[01])日?(?!\d)")
SPACE = re.compile(r"\s+")
REDIRECTS = {301, 302, 303, 307, 308}
RAW_LINK = re.compile(
    r"<a\b[^>]*?href=[\"'](?P<href>[^\"']+)[\"'][^>]*>(?P<title>.*?)</a>(?P<tail>.{0,400})",
    re.I | re.S,
)
CONTENT_BEGIN = "ZJEG_RSS.content.begin"
CONTENT_END = "ZJEG_RSS.content.end"
CONTENT_HINTS = frozenset({
    "article", "content", "detail", "main", "news-content", "text",
    "trs_ueditor", "wzcon", "vsb_content",
})
VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
})


@dataclass(frozen=True)
class FetchedPage:
    url: str
    text: str


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, hostname: str, port: int, address: str, timeout: float):
        super().__init__(hostname, port=port, timeout=timeout)
        self._address = address

    def connect(self) -> None:
        self.sock = socket.create_connection((self._address, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, hostname: str, port: int, address: str, timeout: float):
        super().__init__(hostname, port=port, timeout=timeout, context=ssl.create_default_context())
        self._address = address

    def connect(self) -> None:
        raw = socket.create_connection((self._address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


class SafeSourceClient:
    """Fetch bounded public HTML while pinning the validated DNS result."""

    def __init__(self, *, resolver=socket.getaddrinfo, timeout: float = 10, max_redirects: int = 3):
        self.resolver = resolver
        self.timeout = timeout
        self.max_redirects = max_redirects

    def _address(self, hostname: str, port: int) -> str:
        try:
            values = self.resolver(hostname, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise SourceRequestError("source host cannot be resolved") from exc
        addresses = []
        for value in values:
            address = value[4][0]
            try:
                parsed = ipaddress.ip_address(address)
            except ValueError as exc:
                raise SourceRequestError("source host resolved to an invalid address") from exc
            if not parsed.is_global:
                raise SourceRequestError("source host resolved to a private address")
            if address not in addresses:
                addresses.append(address)
        if not addresses:
            raise SourceRequestError("source host has no public address")
        return addresses[0]

    def fetch(self, value: str) -> FetchedPage:
        current = normalize_source_url(value)
        original_host = urlsplit(current).hostname
        for redirect_count in range(self.max_redirects + 1):
            parts = urlsplit(current)
            port = parts.port or (443 if parts.scheme == "https" else 80)
            address = self._address(parts.hostname or "", port)
            connection = (_PinnedHTTPSConnection if parts.scheme == "https" else _PinnedHTTPConnection)(
                parts.hostname or "", port, address, self.timeout,
            )
            target = parts.path or "/"
            if parts.query:
                target += "?" + parts.query
            try:
                connection.request("GET", target, headers={
                    "Accept": "text/html,application/xhtml+xml;q=0.9,text/plain;q=0.5",
                    "Accept-Encoding": "identity",
                    "User-Agent": "DEK-Source-Preview/1.0",
                    "Connection": "close",
                })
                response = connection.getresponse()
                if response.status in REDIRECTS:
                    if redirect_count >= self.max_redirects:
                        raise SourceRequestError("source redirected too many times")
                    location = response.getheader("Location")
                    if not location:
                        raise SourceRequestError("source redirect is invalid")
                    redirected = normalize_source_url(urljoin(current, location))
                    if urlsplit(redirected).hostname != original_host:
                        raise SourceRequestError("source redirected to another host")
                    current = redirected
                    continue
                if response.status != 200:
                    raise SourceRequestError(f"source returned HTTP {response.status}")
                content_type = (response.getheader("Content-Type") or "").lower()
                if not any(kind in content_type for kind in ("text/html", "application/xhtml+xml", "text/plain")):
                    raise SourceRequestError("source did not return HTML")
                encoding = (response.getheader("Content-Encoding") or "identity").lower()
                if encoding not in {"", "identity"}:
                    raise SourceRequestError("source used an unsupported content encoding")
                length = response.getheader("Content-Length")
                if length and (not length.isdigit() or int(length) > MAX_HTML_BYTES):
                    raise SourceRequestError("source page is too large")
                raw = response.read(MAX_HTML_BYTES + 1)
                if len(raw) > MAX_HTML_BYTES:
                    raise SourceRequestError("source page is too large")
                charset = response.headers.get_content_charset() or "utf-8"
                try:
                    text = raw.decode(charset)
                except (LookupError, UnicodeDecodeError):
                    try:
                        text = raw.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise SourceRequestError("source page encoding is unsupported") from exc
                return FetchedPage(current, text)
            except (OSError, http.client.HTTPException) as exc:
                raise SourceRequestError("source page could not be fetched") from exc
            finally:
                connection.close()
        raise SourceRequestError("source could not be fetched")


class _LinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[dict[str, str]] = []
        self._href = ""
        self._text: list[str] = []
        self._tail: list[str] = []
        self._in_link = False
        self._ignored = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self._ignored += 1
        if self._ignored:
            return
        if tag == "a":
            self._finish_tail()
            values = dict(attrs)
            self._href = values.get("href", "")
            self._text = []
            if values.get("title"):
                self._text.append(values["title"])
            self._in_link = True

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self._ignored:
            self._ignored -= 1
            return
        if self._ignored:
            return
        if tag == "a" and self._in_link:
            self.links.append({"href": self._href, "text": " ".join(self._text), "tail": ""})
            self._in_link = False
            self._tail = []

    def handle_data(self, data):
        if self._ignored:
            return
        cleaned = SPACE.sub(" ", data).strip()
        if not cleaned:
            return
        if self._in_link:
            self._text.append(cleaned)
        elif self.links and len(" ".join(self._tail)) < 240:
            self._tail.append(cleaned)
            self.links[-1]["tail"] = " ".join(self._tail)[:240]

    def _finish_tail(self):
        self._tail = []


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title: list[str] = []
        self.heading: list[str] = []
        self._ignored = 0
        self._in_title = False
        self._in_heading = False

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript", "svg"}:
            self._ignored += 1
        if tag == "title":
            self._in_title = True
        if tag == "h1":
            self._in_heading = True
        if tag in {"p", "div", "li", "br", "tr", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript", "svg"} and self._ignored:
            self._ignored -= 1
            return
        if tag == "title":
            self._in_title = False
        if tag == "h1":
            self._in_heading = False
        if tag in {"p", "div", "li", "tr", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._ignored:
            return
        cleaned = SPACE.sub(" ", data).strip()
        if not cleaned:
            return
        self.parts.append(cleaned + " ")
        if self._in_title:
            self.title.append(cleaned)
        if self._in_heading:
            self.heading.append(cleaned)

    def content(self) -> str:
        lines = [SPACE.sub(" ", line).strip() for line in "".join(self.parts).splitlines()]
        return "\n".join(line for line in lines if len(line) >= 2)


class _ContentBlockParser(HTMLParser):
    """Collect likely article-body blocks without trusting site-specific code."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks: list[dict[str, object]] = []
        self._active: list[dict[str, object]] = []
        self._ignored = 0

    @staticmethod
    def _priority(tag: str, attrs: dict[str, str]) -> int:
        if tag == "article":
            return 4
        if tag == "main":
            return 3
        tokens = set(re.split(r"[^a-z0-9_-]+", (attrs.get("class", "") + " " + attrs.get("id", "")).lower()))
        if tokens & CONTENT_HINTS or any(token.startswith("vsb_content") for token in tokens):
            return 2
        return 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript", "svg"}:
            self._ignored += 1
        if self._ignored:
            return
        for block in self._active:
            if tag not in VOID_TAGS:
                block["depth"] = int(block["depth"]) + 1
            if tag in {"p", "div", "li", "br", "tr", "h1", "h2", "h3"}:
                block["parts"].append("\n")
        values = {key: value or "" for key, value in attrs}
        priority = self._priority(tag, values)
        if priority:
            block = {"tag": tag, "depth": 1, "priority": priority, "parts": []}
            self.blocks.append(block)
            self._active.append(block)

    def handle_startendtag(self, tag, attrs):
        if not self._ignored and tag in {"br", "hr"}:
            for block in self._active:
                block["parts"].append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript", "svg"} and self._ignored:
            self._ignored -= 1
            return
        if self._ignored:
            return
        finished = []
        for block in self._active:
            if tag in {"p", "div", "li", "tr", "h1", "h2", "h3"}:
                block["parts"].append("\n")
            block["depth"] = int(block["depth"]) - 1
            if block["depth"] == 0:
                finished.append(block)
        for block in finished:
            self._active.remove(block)

    def handle_data(self, data):
        if self._ignored:
            return
        cleaned = SPACE.sub(" ", data).strip()
        if cleaned:
            for block in self._active:
                block["parts"].append(cleaned + " ")

    def best(self) -> str:
        candidates: list[tuple[int, int, str]] = []
        for block in self.blocks:
            raw = "".join(block["parts"])
            lines = [SPACE.sub(" ", line).strip() for line in raw.splitlines()]
            text = "\n".join(line for line in lines if len(line) >= 2)
            if len(text) >= 30:
                candidates.append((int(block["priority"]), min(len(text), 20_000), text))
        if not candidates:
            return ""
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return candidates[0][2]


def _parser_input(value: str) -> str:
    # Some government CMS templates wrap real list rows in XML CDATA.
    return value.replace("<![CDATA[", "").replace("]]>", "")


def _article_body(value: str) -> str:
    begin = value.find(CONTENT_BEGIN)
    end = value.find(CONTENT_END, begin + len(CONTENT_BEGIN)) if begin >= 0 else -1
    if begin >= 0 and end > begin:
        fragment = value[begin + len(CONTENT_BEGIN):end]
        fragment = fragment.removeprefix("-->").rstrip().removesuffix("<!--")
        parser = _TextParser()
        parser.feed(fragment)
        body = parser.content()
        if len(body) >= 30:
            return body
    parser = _ContentBlockParser()
    parser.feed(_parser_input(value))
    return parser.best()


def _date(value: str) -> str:
    match = DATE_PATTERN.search(value)
    if not match:
        return ""
    year, month, day = (int(item) for item in match.groups())
    return f"{year:04d}-{month:02d}-{day:02d}"


def _plain_html(value: str) -> str:
    return SPACE.sub(" ", unescape(re.sub(r"<[^>]+>", " ", value))).strip()


def _candidate_links(page: FetchedPage, limit: int = 8) -> list[dict[str, str]]:
    parser = _LinkParser()
    parser.feed(_parser_input(page.text))
    host = urlsplit(page.url).hostname
    candidates: list[tuple[int, str, dict[str, str]]] = []
    seen: set[str] = set()
    raw_links = list(parser.links)
    # Government CMS pages sometimes place real rows inside JavaScript/XML
    # literals. Parse bounded anchor snippets as data; fetched URLs still pass
    # the same normalization, host and public-IP checks below.
    raw_links.extend({
        "href": match.group("href"),
        "text": _plain_html(match.group("title")),
        "tail": _plain_html(match.group("tail")),
    } for match in RAW_LINK.finditer(page.text))
    for raw in raw_links:
        title = SPACE.sub(" ", raw["text"]).strip().lstrip("·• ")
        if not 5 <= len(title) <= 240 or raw["href"].startswith(("#", "javascript:", "mailto:")):
            continue
        try:
            url = normalize_source_url(urljoin(page.url, raw["href"]))
        except SourceRequestError:
            continue
        if urlsplit(url).hostname != host or url in seen:
            continue
        seen.add(url)
        published = _date(raw["tail"] + " " + title)
        score = (4 if published else 0) + (2 if any(mark in title for mark in "？?") else 0)
        candidates.append((score, published, {"title": title, "date": published, "source_url": url}))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]["source_url"]), reverse=True)
    return [item for _, _, item in candidates[:limit]]


def analyze_source(url: str, *, client=None, sample_limit: int = 3, skip_urls=()) -> list[dict[str, str]]:
    """Return reviewable samples for a common same-host list/detail source."""
    if not 1 <= sample_limit <= 10:
        raise ValueError("sample limit must be between 1 and 10")
    client = client or SafeSourceClient()
    skipped = frozenset(normalize_source_url(value) for value in skip_urls)
    listing = client.fetch(url)
    links = _candidate_links(listing, limit=max(sample_limit * 5, sample_limit))
    samples: list[dict[str, str]] = []
    for link in links:
        if link["source_url"] in skipped:
            continue
        try:
            detail = client.fetch(link["source_url"])
        except SourceRequestError:
            continue
        parser = _TextParser()
        parser.feed(_parser_input(detail.text))
        heading = SPACE.sub(" ", " ".join(parser.heading or parser.title)).strip()
        question = heading if 5 <= len(heading) <= 300 else link["title"]
        if link["title"] and (heading.endswith(link["title"]) or len(heading) > len(link["title"]) * 3 // 2):
            question = link["title"]
        body = _article_body(detail.text)
        if question and body.startswith(question):
            body = body[len(question):].lstrip()
        answer = body[:4000].strip()
        published = _date(body[:1500]) or link["date"]
        if not question or len(answer) < 20:
            continue
        samples.append({
            "title": link["title"], "question": question, "answer": answer,
            "date": published, "source_url": detail.url,
        })
        if len(samples) >= sample_limit:
            break
    if not samples:
        raise SourceRequestError("automatic recognition found no reviewable samples")
    return samples
