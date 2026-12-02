"""Read editorial articles from a bounded set of public publisher indexes."""

import asyncio
import re
import ssl
from dataclasses import dataclass
from html.parser import HTMLParser
from time import monotonic
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import aiohttp


@dataclass(frozen=True)
class Document:
    url: str
    title: str
    text: str


@dataclass(frozen=True)
class _Source:
    host: str
    article_path: str
    body_class: str
    indexes: tuple[str, ...]


_SOURCES = {
    "games": _Source(
        "factorio.com", r"/blog/post/fff-\d+", "panel-inset-lighter",
        ("/blog/", *(f"/blog/{page}" for page in range(2, 31))),
    ),
    "lol": _Source(
        "www.leagueoflegends.com", r"/en-us/news/dev/[a-z0-9-]+/", "richText",
        ("/en-us/news/dev/", "/en-us/sitemap_loc.xml"),
    ),
    "geography": _Source(
        "science.nasa.gov", r"/earth/earth-observatory/[a-z0-9-]+/", "entry-content",
        ("/earth/earth-observatory/image-of-the-day/",
         *(f"/wp-sitemap-posts-post-{page}.xml" for page in range(27, 0, -1))),
    ),
    "culture": _Source(
        "blogs.loc.gov", r"/folklife/\d{4}/(?:0[1-9]|1[0-2])/[a-z0-9-]+/", "entry-content",
        ("/folklife/", "/folklife/post-sitemap2.xml", "/folklife/post-sitemap.xml"),
    ),
    "science": _Source(
        "www.eso.org", r"/public/news/eso\d{4}[a-z]?/", "left-column",
        ("/public/news/", *(f"/public/news/list/{page}/" for page in range(2, 21))),
    ),
}
_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_SKIP = frozenset("script style noscript template iframe svg nav footer aside form dialog".split())
_MAX_HTML = 1_500_000
_MAX_TEXT = 12_000
_TLS = ssl.create_default_context()
# Keys are chosen from the finite publisher configuration. Only cleaned URLs are cached.
_index_cache = {}


def _article_url(source, base, raw):
    if not isinstance(raw, str) or not raw or len(raw) >= 512:
        return None
    raw = raw.strip()
    if any(ord(c) < 33 for c in raw) or any(c in raw for c in "\\%?#"):
        return None
    if any(part in (".", "..") for part in raw.split("/")):
        return None
    try:
        parts = urlsplit(urljoin(base, raw))
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc != source.host:
        return None
    path = parts.path.rstrip("/")
    if source.article_path.endswith("/"):
        path += "/"
    if re.fullmatch(source.article_path, path):
        return f"https://{source.host}{path}"
    return None


class _Page(HTMLParser):
    def __init__(self, source, url, *, index=False):
        super().__init__(convert_charrefs=True)
        self.source = source
        self.url = url
        self.index = index
        self.stack = []
        self.links = {}
        self.title = []
        self.heading = []
        self.paragraphs = []
        self.words = []
        self.end_of_story = False

    def _paragraph(self):
        clean = " ".join("".join(self.words).split())
        if len(clean) >= 35:
            self.paragraphs.append(clean)
        self.words.clear()

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        classes = (values.get("class") or "").split()
        tokens = [*classes, values.get("id") or ""]
        _, hidden, body, block = self.stack[-1] if self.stack else ("", False, False, "")
        hidden = hidden or tag in _SKIP or "hidden" in values or values.get("aria-hidden") == "true"
        hidden = hidden or any(re.search(r"(?:^|[-_])(?:comments?|replies|disqus)(?:$|[-_])", t, re.I) for t in tokens)
        body = body or self.source.body_class in classes
        if tag == "a" and self.index and not hidden:
            # The NASA list also links to topic overviews in its menu.
            if self.source != _SOURCES["geography"] or "hds-content-item-thumbnail" in classes:
                url = _article_url(self.source, self.url, values.get("href"))
                if url:
                    self.links[url] = None
        if tag in ("p", "li", "h3") and body and not hidden:
            self._paragraph()
            block = tag
        elif tag == "h1" and self.heading:
            block = ""
        elif tag in ("h1", "title") and not hidden:
            block = tag
        if tag == "br" and not hidden:
            self.words.append(" ")
        if tag not in _VOID:
            self.stack.append((tag, hidden, body, block))

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] != tag:
                continue
            _, hidden, body, block = self.stack[i]
            if not hidden and body and tag == block:
                if tag == "h3":
                    label = "".join(self.words).strip().lower()
                    if self.source == _SOURCES["science"] and label in ("notes", "more information", "contacts"):
                        self.end_of_story = True
                    self.words.clear()
                elif tag in ("p", "li"):
                    self._paragraph()
            del self.stack[i:]
            break

    def handle_data(self, data):
        if self.index or not self.stack:
            return
        _, hidden, body, block = self.stack[-1]
        if hidden:
            return
        if block == "h1":
            self.heading.append(data)
        elif block == "title":
            self.title.append(data)
        elif body and block in ("p", "li", "h3") and not self.end_of_story:
            self.words.append(data)

    def document(self):
        self._paragraph()
        title = " ".join("".join(self.heading or self.title).split())
        if self.source == _SOURCES["games"] and not self.heading:
            title = title.removesuffix(" | Factorio")
        title = title[:220]
        text = "\n\n".join(self.paragraphs)[:_MAX_TEXT]
        if title and len(text) >= 280:
            return Document(self.url, title, text)
        return None


class PageGone(Exception):
    """The publisher has permanently removed this page."""


async def _fetch(session, url, *, max_bytes, allowed_redirect):
    """Check each redirect before connecting. Bound decoded as well as advertised size."""
    for _ in range(3):
        async with session.get(url, allow_redirects=False, ssl=_TLS, timeout=aiohttp.ClientTimeout(total=10)) as response:
            if response.status in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location:
                    return None
                destination = urljoin(url, location)
                if not allowed_redirect(destination):
                    return None
                url = destination
                continue
            if response.status in (404, 410):
                raise PageGone()
            if response.status != 200 or (response.content_length or 0) > max_bytes:
                return None
            if response.content_type not in ("text/html", "application/xhtml+xml", "application/xml", "text/xml"):
                return None
            body = bytearray()
            async for chunk in response.content.iter_chunked(32_768):
                if len(body) + len(chunk) > max_bytes:
                    return None
                body.extend(chunk)
            return url, body.decode("utf-8-sig")
    return None


def _parse_index(source, url, body):
    if url.endswith(".xml"):
        # Our publishers use plain sitemap XML. Reject all DTDs or entity declarations.
        if "<!DOCTYPE" in body.upper() or "<!ENTITY" in body.upper():
            return None
        root = ElementTree.fromstring(body)
        urls = dict.fromkeys(_article_url(source, url, loc.text)
                             for loc in root.findall("{*}url/{*}loc"))
        urls.pop(None, None)
    else:
        page = _Page(source, url, index=True)
        page.feed(body)
        page.close()
        urls = page.links
    return tuple(urls)


async def _index(session, source, index_no):
    path = source.indexes[index_no]
    url = f"https://{source.host}{path}"
    cached = _index_cache.get(url)
    if cached and monotonic() < cached[0]:
        return cached[1]
    try:
        result = await _fetch(session, url, max_bytes=8_000_000 if path.endswith("sitemap_loc.xml") else _MAX_HTML,
                              allowed_redirect=lambda destination: destination == url)
    except PageGone:
        # A retired archive should no longer stand in the way of later archives.
        return ()
    if result is None:
        return None
    _, body = result
    result_urls = await asyncio.to_thread(_parse_index, source, url, body)
    if result_urls is not None:
        _index_cache[url] = (monotonic() + 1800, result_urls)
    return result_urls


_ERRORS = (aiohttp.ClientError, OSError, TimeoutError, ValueError, UnicodeError, ElementTree.ParseError)


async def _read_index(session, source, page):
    try:
        return await _index(session, source, page)
    except _ERRORS:
        return None


def _seen_keys(source, seen_urls):
    keys = set()
    for url in seen_urls:
        if not isinstance(url, str):
            continue
        url = url.split("#", 1)[0].split("?", 1)[0]
        if source == _SOURCES["games"]:
            url = url.replace("https://www.factorio.com/", "https://factorio.com/", 1)
        if source == _SOURCES["lol"]:
            url = re.sub(r"^https://www\.leagueoflegends\.com/[a-z]{2}-[a-z]{2}/",
                         "https://www.leagueoflegends.com/en-us/", url)
        keys.add(url.rstrip("/"))
    return keys


def _parse_article(source, url, body):
    article = _Page(source, url)
    article.feed(body)
    article.close()
    return article.document()


def canonical_article_url(topic, url):
    source = _SOURCES.get(topic)
    if source is None or not isinstance(url, str):
        return None
    base = f"https://{source.host}/"
    return _article_url(source, base, url) if url.startswith(base) else None


async def read_document(session, topic, url):
    """Re-open a saved publisher article using the same allowlist as discovery."""
    canonical = canonical_article_url(topic, url)
    if canonical is None:
        return None
    source = _SOURCES[topic]
    base = f"https://{source.host}/"
    try:
        result = await _fetch(session, canonical, max_bytes=_MAX_HTML,
                              allowed_redirect=lambda target: _article_url(source, base, target) is not None)
        if result is None:
            return None
        final_url, body = result
        canonical = _article_url(source, base, final_url)
        return await asyncio.to_thread(_parse_article, source, canonical, body)
    except _ERRORS:
        return None


async def next_document(session, topic, cursor, seen_urls):
    """Read one new article, at most two index pages and three candidate articles.

    The opaque JSON string tracks the archive page, last attempted URL and latest
    headline. A fresh headline restarts at the front. Article failures advance the
    cursor. Missing archives (404/410) are skipped, transient index failures
    preserve their position. Completed archives wrap around to retry skipped articles.
    """
    source = _SOURCES[topic]
    page, last, head = 0, "", ""
    if isinstance(cursor, str):
        parts = cursor.split("|")
        if len(parts) == 3 and parts[0].isascii() and parts[0].isdigit() and len(parts[0]) <= 3:
            page, last, head = int(parts[0]) % len(source.indexes), parts[1], parts[2]
    latest = await _read_index(session, source, 0)
    if latest is None:
        return None, cursor
    if latest and head != latest[0]:
        page, last, head = 0, "", latest[0]
    seen = _seen_keys(source, seen_urls)
    attempts = 0
    for _ in range(2 if page == 0 else 1):
        links = latest if page == 0 else await _read_index(session, source, page)
        if links is None:
            return None, f"{page}|{last}|{head}"
        start = links.index(last) + 1 if last in links else 0
        for url in links[start:]:
            if url.rstrip("/") in seen:
                continue
            last = url
            attempts += 1
            try:
                document = await read_document(session, topic, url)
            except PageGone:
                document = None
            if document and document.url.rstrip("/") not in seen:
                return document, f"{page}|{last}|{head}"
            if attempts >= 3:
                return None, f"{page}|{last}|{head}"
        page, last = (page + 1) % len(source.indexes), ""
    return None, f"{page}|{last}|{head}"
