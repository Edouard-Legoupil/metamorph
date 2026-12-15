"""Candidate discovery for a reference site.

The previous implementation fetched the declared page once, kept same-origin
links, and used each link's anchor text as the document body. Two consequences:
every candidate had a content hash of its *title*, so the registry filled with
rows carrying no text, and re-running discovery produced identical hashes and was
therefore entirely suppressed — the list never changed.

This module does what the screen promises:

* fetches each linked page (bounded, concurrent) and keeps its **text**;
* extracts the metadata a curator needs to decide without opening the PDF:
  title, description, canonical URL, content type, publication date, language;
* hashes the extracted text, so a page that changed produces a new version and a
  page that did not is a genuine duplicate;
* sends Cloudflare Access credentials when the site is protected. Without them a
  protected site returns a login page with status 200, which would silently
  become a "document" whose body is a sign-in form.

Crawling is bounded by depth, page count and ``robots.txt``. It is not a mirror:
a reference site is a curated list of documents. Sitemaps are consulted because a
real documentation site hides its documents two or three clicks deep, where link
following alone never reaches them.
"""

from __future__ import annotations

import glob
import hashlib
import logging
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urldefrag, urljoin, urlparse

import httpx

from app.core import runtime_settings
from app.services import document_access, net_guard
from app.services.kb import fetch_policy

log = logging.getLogger(__name__)

USER_AGENT = "Metamorph-KB/1.0 (+knowledge base builder)"
PAGE_TIMEOUT = float(os.getenv("KB_DISCOVERY_PAGE_TIMEOUT", "8"))
# Extraction cap per page. Documents are enqueued, not fetched, so a page with
# many links costs nothing until its turn: the old value of 40 truncated the link
# list on link-heavy pages and dropped documents that sat below the navigation.
MAX_LINKS = int(os.getenv("KB_DISCOVERY_MAX_LINKS", "400"))
# Documents are the product, so the budget is per-document as well as per-page.
MAX_FETCHES = int(os.getenv("KB_DISCOVERY_MAX_FETCHES", "150"))
# Four concurrent requests is enough to be quick and few enough to be polite.
WORKERS = int(os.getenv("KB_DISCOVERY_WORKERS", "4"))
# Minimum seconds between request starts, before any robots.txt Crawl-delay.
BASE_INTERVAL = float(os.getenv("KB_DISCOVERY_MIN_INTERVAL", "0.15"))
RATE_LIMIT_RETRIES = int(os.getenv("KB_DISCOVERY_RATE_LIMIT_RETRIES", "1"))
MAX_RETRY_WAIT = float(os.getenv("KB_DISCOVERY_MAX_RETRY_WAIT", "20"))
# Ceiling for the adaptive interval. A site that answers 429 to everything is
# better served by a shorter, resumable run than by one that crawls at 5s per
# request for half an hour: measured, an uncapped backoff turned a 150-page crawl
# into 24 minutes.
MAX_INTERVAL = float(os.getenv("KB_DISCOVERY_MAX_INTERVAL", "1.5"))
# Wall-clock budget for one run. Not the same as MAX_FETCHES: a polite crawl of
# 150 pages legitimately needs minutes, and an HTTP request cannot wait for that.
TIME_BUDGET = float(os.getenv("KB_DISCOVERY_TIME_BUDGET", "120"))
# 0 = the seed page only, 1 = its links, 2 = links of links. Two levels is what
# reaches a document that sits behind a section index page.
MAX_DEPTH = int(os.getenv("KB_DISCOVERY_MAX_DEPTH", "2"))
MAX_SITEMAPS = int(os.getenv("KB_DISCOVERY_MAX_SITEMAPS", "5"))
MAX_SITEMAP_URLS = int(os.getenv("KB_DISCOVERY_MAX_SITEMAP_URLS", "200"))
RESPECT_ROBOTS = os.getenv("KB_DISCOVERY_RESPECT_ROBOTS", "true").lower() != "false"
OCR_MAX_PAGES = int(os.getenv("KB_OCR_MAX_PAGES", "15"))
OCR_DPI = int(os.getenv("KB_OCR_DPI", "200"))
# Prose is capped low on purpose: 200k characters of a web page or a PDF is
# already far more than a card or a chunk will ever use, and a runaway page
# should not become a runaway row.
MAX_TEXT_CHARS = int(os.getenv("KB_DISCOVERY_MAX_TEXT_CHARS", "200000"))
# A record file is not prose. 124 IATI activities convert to 8.6M characters and
# every one of them is a distinct fact, so the prose ceiling would have kept the
# first three activities and dropped the rest without saying so. Kept in step
# with ``markdown.XML_MAX_CHARS``: the converter reports what it dropped, and
# this ceiling must not drop more afterwards.
MAX_STRUCTURED_CHARS = int(os.getenv("KB_DISCOVERY_MAX_STRUCTURED_CHARS", "12000000"))


def _refresh_settings() -> None:
    """Recompute discovery limits when the administration screen changes them."""
    global PAGE_TIMEOUT, MAX_LINKS, MAX_FETCHES, WORKERS, BASE_INTERVAL
    global RATE_LIMIT_RETRIES, MAX_RETRY_WAIT, MAX_INTERVAL, TIME_BUDGET, MAX_DEPTH
    global MAX_SITEMAPS, MAX_SITEMAP_URLS, RESPECT_ROBOTS, OCR_MAX_PAGES, OCR_DPI
    global MAX_TEXT_CHARS, MAX_STRUCTURED_CHARS
    PAGE_TIMEOUT = runtime_settings.get_float("KB_DISCOVERY_PAGE_TIMEOUT", 8.0)
    MAX_LINKS = runtime_settings.get_int("KB_DISCOVERY_MAX_LINKS", 400)
    MAX_FETCHES = runtime_settings.get_int("KB_DISCOVERY_MAX_FETCHES", 150)
    WORKERS = runtime_settings.get_int("KB_DISCOVERY_WORKERS", 4)
    BASE_INTERVAL = runtime_settings.get_float("KB_DISCOVERY_MIN_INTERVAL", 0.15)
    RATE_LIMIT_RETRIES = runtime_settings.get_int("KB_DISCOVERY_RATE_LIMIT_RETRIES", 1)
    MAX_RETRY_WAIT = runtime_settings.get_float("KB_DISCOVERY_MAX_RETRY_WAIT", 20.0)
    MAX_INTERVAL = runtime_settings.get_float("KB_DISCOVERY_MAX_INTERVAL", 1.5)
    TIME_BUDGET = runtime_settings.get_float("KB_DISCOVERY_TIME_BUDGET", 120.0)
    MAX_DEPTH = runtime_settings.get_int("KB_DISCOVERY_MAX_DEPTH", 2)
    MAX_SITEMAPS = runtime_settings.get_int("KB_DISCOVERY_MAX_SITEMAPS", 5)
    MAX_SITEMAP_URLS = runtime_settings.get_int("KB_DISCOVERY_MAX_SITEMAP_URLS", 200)
    RESPECT_ROBOTS = runtime_settings.get_bool("KB_DISCOVERY_RESPECT_ROBOTS", True)
    OCR_MAX_PAGES = runtime_settings.get_int("KB_OCR_MAX_PAGES", 15)
    OCR_DPI = runtime_settings.get_int("KB_OCR_DPI", 200)
    MAX_TEXT_CHARS = runtime_settings.get_int("KB_DISCOVERY_MAX_TEXT_CHARS", 200000)
    MAX_STRUCTURED_CHARS = runtime_settings.get_int("KB_DISCOVERY_MAX_STRUCTURED_CHARS", 12000000)


runtime_settings.register(_refresh_settings)

STRUCTURED_PARSERS = {"xml"}

DOCUMENT_EXTENSIONS = (
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".csv", ".txt", ".md", ".json", ".xml", ".epub", ".odt", ".ods", ".rtf",
)

# Marketed as HTML but never useful as knowledge: skip before fetching.
SKIP_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css", ".js",
    ".zip", ".gz", ".tar", ".mp4", ".mp3", ".woff", ".woff2", ".ttf",
)
SKIP_PATH_HINTS = ("/login", "/signin", "/sign-in", "/auth/", "/cdn-cgi/", "/logout")


class _HeaderOverride:
    """A shared client, with the per-request headers this page needs.

    The referer differs by page and the Accept header differs for a document, so
    a persistent client's defaults are not enough. httpx takes ``headers`` per
    request, which merge over the client's defaults — this only forwards it, and
    exists so the shared-client path keeps the same ``.get()`` shape as a fresh
    client.
    """

    def __init__(self, client, headers):
        self._client = client
        self._headers = headers

    def get(self, url: str, **kwargs):
        merged = {**self._headers, **(kwargs.pop("headers", None) or {})}
        return self._client.get(url, headers=merged, **kwargs)

    def post(self, url: str, **kwargs):
        merged = {**self._headers, **(kwargs.pop("headers", None) or {})}
        return self._client.post(url, headers=merged, **kwargs)

    @property
    def cookies(self):
        return self._client.cookies


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# ----------------------------------------------------------------------
# Cloudflare Access
# ----------------------------------------------------------------------
def cloudflare_headers(
    client_id: Optional[str], client_secret: Optional[str], token_url: Optional[str],
) -> Tuple[Dict[str, str], Optional[str]]:
    """Headers for a protected site, and a note describing what was used.

    The mechanism lives in ``services/document_access.py``: a service token is
    presented as ``CF-Access-Client-Id`` / ``CF-Access-Client-Secret``, and a
    bearer is minted only when the operator configured a token URL for their own
    Access domain.
    """
    def post(url: str, data: Any = None, headers: Any = None):
        return net_guard.GuardedClient(
            headers={"User-Agent": USER_AGENT}, timeout=10.0
        ).post(url, data=data, headers=headers)

    return document_access.access_headers(
        client_id, client_secret, token_url, post=post, timeout=10.0
    )


# ----------------------------------------------------------------------
# Metadata extraction
# ----------------------------------------------------------------------
def _clean(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _meta(soup, *names: str) -> Optional[str]:
    for name in names:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            value = _clean(tag["content"])
            if value:
                return value
    return None


def _parse_date(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    text = value.strip()
    for pattern in (r"(\d{4})-(\d{2})-(\d{2})", r"(\d{4})-(\d{2})", r"(\d{4})"):
        match = re.search(pattern, text)
        if match:
            parts = match.groups()
            return "-".join(parts) if len(parts) > 1 else f"{parts[0]}-01-01"
    return None


def _date_from_url(url: str) -> Optional[str]:
    match = re.search(r"/(\d{4})/(\d{2})/", url) or re.search(r"/(\d{4})-(\d{2})", url)
    if match:
        return f"{match.group(1)}-{match.group(2)}-01"
    match = re.search(r"/(20\d{2})/", url)
    return f"{match.group(1)}-01-01" if match else None


def ocr_available() -> bool:
    """Whether the image carries tesseract and poppler."""
    return bool(shutil.which("tesseract") and shutil.which("pdftoppm"))


def ocr_pdf(content: bytes, max_pages: Optional[int] = None) -> Tuple[str, Optional[str]]:
    """Text from a scanned PDF by rendering pages and running OCR.

    Scanned documents have no text layer, so ``PdfReader.extract_text`` returns
    nothing and the document would enter the registry as an empty row that can
    never be ingested. Rendering with ``pdftoppm`` and running ``tesseract`` is the
    only way to make them usable.

    Bounded deliberately: the first ``max_pages`` pages at 200 dpi. A 200-page
    scan is minutes of CPU for a document a curator has not yet accepted, and the
    first pages are enough to judge relevance.
    """
    if max_pages is None:
        max_pages = OCR_MAX_PAGES

    if not ocr_available():
        return "", "OCR unavailable (tesseract/poppler not installed)"

    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as workdir:
        pdf_path = os.path.join(workdir, "input.pdf")
        with open(pdf_path, "wb") as handle:
            handle.write(content)

        prefix = os.path.join(workdir, "page")
        try:
            subprocess.run(
                ["pdftoppm", "-r", str(OCR_DPI), "-png", "-l", str(max_pages), pdf_path, prefix],
                check=True,
                capture_output=True,
                timeout=180,
            )
        except subprocess.CalledProcessError as exc:
            return "", f"PDF rendering failed: {exc.stderr[:120]!r}"
        except subprocess.TimeoutExpired:
            return "", "PDF rendering timed out"

        pages = sorted(glob.glob(f"{prefix}*.png"))
        if not pages:
            return "", "PDF rendered no pages"

        texts: List[str] = []
        for page in pages:
            try:
                result = subprocess.run(
                    ["tesseract", page, "stdout", "-l", "eng", "--psm", "3"],
                    check=True,
                    capture_output=True,
                    timeout=120,
                    text=True,
                )
                if result.stdout.strip():
                    texts.append(result.stdout)
            except Exception:
                continue

        text = ocr_pages_to_text(texts)
        if not text:
            return "", "OCR produced no text"
        return text[:MAX_TEXT_CHARS], f"OCR ({len(pages)} page(s))"


def ocr_pages_to_text(pages: List[str]) -> str:
    """Join per-page OCR output without flattening it.

    The page texts used to be joined with spaces and collapsed, so a 20-page
    scan reached the chunker as one paragraph with no structure: it could not
    be split at a heading, extraction saw none, and the document produced one
    enormous chunk. A page boundary is a paragraph boundary, and tesseract's
    own line breaks are what let the text joiner rebuild paragraphs inside each
    page.
    """
    return "\n\n".join(item.strip() for item in pages if item and item.strip())


def extract_binary_markdown(
    content: bytes, content_type: str, url: str
) -> Tuple[str, str, Optional[str]]:
    """Markdown of a non-HTML document, the parser that produced it, and a note.

    Without this a discovered PDF is a title with no body: it enters the registry,
    then fails ingestion with "no content".

    The body is **Markdown, not flattened text**. It used to be the latter: every
    run of whitespace was collapsed, newlines included, so a 91-page PDF became
    one paragraph and the parts of the pipeline written against structure —
    chunking splits on `## `, extraction reads `#`/`|`/`- ` — never saw any. See
    ``services/kb/markdown.py`` for what each format keeps and what it cannot.

    A scanned PDF is still OCR'd: it has no text layer to convert, and an empty
    row is a document a curator can never use.
    """
    from app.services.kb import markdown as markdown_lib

    body, parser, note = markdown_lib.to_markdown(content, content_type, url)
    if body:
        return _capped(body, parser, note)

    lower = (url or "").lower()
    is_pdf = "pdf" in (content_type or "").lower() or lower.endswith(".pdf")
    if is_pdf:
        ocr_text, ocr_note = ocr_pdf(content)
        if ocr_text:
            return plain_text_to_markdown(ocr_text)[:MAX_TEXT_CHARS], "ocr", ocr_note
        return "", "none", f"PDF has no text layer and {ocr_note}"
    return "", "none", note or f"no extractor for {content_type or 'unknown type'}"


def _capped(
    body: str, parser: Optional[str], note: Optional[str]
) -> Tuple[str, Optional[str], Optional[str]]:
    """Apply the size ceiling for this format, and say when it bites.

    The truncation used to be silent for every format. A curator reading
    "ingested" had no way to learn that 97% of a file never made it, which is the
    same failure as claiming a converter ran when it did not.
    """
    ceiling = MAX_STRUCTURED_CHARS if (parser or "") in STRUCTURED_PARSERS else MAX_TEXT_CHARS
    if len(body) <= ceiling:
        return body, parser, note
    message = f"text truncated at {ceiling:,} characters; the remainder was not ingested"
    return body[:ceiling], parser, f"{note}; {message}" if note else message


def extract_binary_text(content: bytes, content_type: str, url: str) -> Tuple[str, Optional[str]]:
    """Backward-compatible two-tuple: ``(markdown, note)``."""
    body, _parser, note = extract_binary_markdown(content, content_type, url)
    return body, note


def plain_text_to_markdown(text: str) -> str:
    """OCR output is already line-broken prose; give it paragraph breaks."""
    from app.services.kb import markdown as markdown_lib

    return markdown_lib.text_to_markdown(text)


def _content_type(response: httpx.Response, url: str) -> str:
    declared = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
    if declared and declared not in {"application/octet-stream"}:
        return declared
    lower = url.lower()
    if lower.endswith(".pdf"):
        return "application/pdf"
    if lower.endswith((".xlsx", ".xls", ".csv", ".ods")):
        return "text/csv"
    if lower.endswith((".doc", ".docx", ".odt", ".rtf")):
        return "application/msword"
    if lower.endswith((".ppt", ".pptx", ".odp")):
        return "application/vnd.ms-powerpoint"
    if lower.endswith((".txt", ".md")):
        return "text/plain"
    if lower.endswith((".json", ".xml")):
        return "application/json"
    return declared or "text/html"


class Pacer:
    """Polite request pacing with adaptive backoff.

    Without this, six concurrent fetches hammer a public site and it answers 429.
    Measured on a live government portal: 282 of ~400 requests were rate-limited,
    so discovery lost most of the site *and* behaved badly toward it.

    Two mechanisms:

    * a minimum interval between request starts, which can be seeded from
      ``robots.txt`` ``Crawl-delay``;
    * on a 429 or 503 the interval is multiplied, and requests wait, so the crawl
      slows down as a whole rather than retrying into the same wall.
    """

    def __init__(self, min_interval: float = 0.0, max_interval: float = 5.0) -> None:
        self._lock = threading.Lock()
        self._interval = max(0.0, min_interval)
        self._max = max(self._interval, max_interval)
        self._next_at = 0.0

    @property
    def interval(self) -> float:
        return round(self._interval, 3)

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = max(0.0, self._next_at - now)
            self._next_at = max(now, self._next_at) + self._interval
        if delay > 0:
            time.sleep(delay)

    def penalise(self, retry_after: Optional[float] = None) -> float:
        """Slow the crawl after a refusal. Returns the new interval."""
        with self._lock:
            if retry_after and retry_after > 0:
                self._interval = min(self._max, max(self._interval, retry_after))
            else:
                self._interval = min(self._max, max(0.25, self._interval * 2))
            return self._interval

    def relax(self) -> None:
        """Ease off the backoff slowly after successes, never below the floor."""
        with self._lock:
            if self._interval > 0.05:
                self._interval = max(0.05, self._interval * 0.98)


def _retry_after(response: httpx.Response) -> Optional[float]:
    """Seconds to wait from a ``Retry-After`` header, if it is a plain number."""
    value = response.headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value.strip()))
    except Exception:
        return None


def _host(url: str) -> str:
    """Bare hostname, port stripped.

    ``urlparse(...).netloc`` carries ``host:port``; comparing netlocs made
    ``localhost:45049`` and an allowlisted ``localhost`` different hosts, which
    silently rejected every explicitly permitted document host.
    """
    try:
        return (urlparse(url).hostname or "").lower().removeprefix("www.")
    except Exception:
        return ""


def same_site(a: str, b: str) -> bool:
    """Whether two URLs belong to the same site (ignoring a leading ``www.``)."""
    host_a, host_b = _host(a), _host(b)
    return bool(host_a) and host_a == host_b


def safe_canonical(declared: Optional[str], page_url: str) -> Tuple[Optional[str], Optional[str]]:
    """Accept a ``<link rel=canonical>`` only when it stays on this site.

    A canonical is meant to name the authoritative copy of *the same* content. In
    practice sites publish staging or CDN hosts there — measured on
    qatarfund.org.qa, whose canonical points at an Azure staging hostname — and
    adopting it verbatim would write a foreign host into the registry and into
    every card's provenance. The declared URL is the honest answer when the tag
    disagrees, and the disagreement is returned so a run log can show it.
    """
    if not declared:
        return None, None
    try:
        absolute = urljoin(page_url, declared)
    except Exception:
        return None, None
    if same_site(absolute, page_url):
        return absolute, None
    return None, absolute


def extract_metadata(response: httpx.Response, url: str) -> Dict[str, Any]:
    """Title, description, dates and body text for one fetched page.

    HTML is reduced to its readable text: scripts, styles, navigation and
    footers are dropped, because they pollute retrieval and they inflate the hash
    with content that changes for reasons unrelated to the document.
    """
    content_type = _content_type(response, url)
    is_html = "html" in content_type or content_type == ""

    if not is_html:
        body, parser, note = extract_binary_markdown(
            response.content or b"", content_type, url
        )
        return {
            "title": None,
            "description": None,
            "content_type": content_type,
            "publication_date": _date_from_url(url),
            "language": None,
            "content_text": body,
            "extraction_note": note,
            # Which converter actually ran. The ingestion record is the only place
            # a real conversion can be told from a fallback.
            "parser_used": parser,
            "bytes": len(response.content or b""),
            "kind": "binary",
        }

    try:
        from bs4 import BeautifulSoup
    except Exception:  # pragma: no cover
        return {
            "title": None,
            "description": None,
            "content_type": content_type,
            "publication_date": _date_from_url(url),
            "language": None,
            "content_text": _clean(response.text)[:MAX_TEXT_CHARS],
            "bytes": len(response.content or b""),
            "kind": "html",
        }

    soup = BeautifulSoup(response.text, "html.parser")

    title = _meta(soup, "og:title", "twitter:title")
    if not title and soup.title and soup.title.string:
        title = _clean(soup.title.string)
    if not title:
        h1 = soup.find("h1")
        title = _clean(h1.get_text(" ", strip=True)) if h1 else None

    description = _meta(soup, "og:description", "description", "twitter:description")

    declared_canonical = None
    link = soup.find("link", rel=lambda value: value and "canonical" in value)
    if link and link.get("href"):
        declared_canonical = link["href"]
    canonical, canonical_ignored = safe_canonical(declared_canonical, url)

    published = _parse_date(
        _meta(
            soup,
            "article:published_time",
            "date",
            "datepublished",
            "dc.date",
            "dcterms.created",
            "publication_date",
        )
    )
    if not published:
        time_tag = soup.find("time")
        if time_tag:
            published = _parse_date(time_tag.get("datetime") or time_tag.get_text(" ", strip=True))
    if not published:
        published = _date_from_url(url)

    language = None
    html_tag = soup.find("html")
    if html_tag and html_tag.get("lang"):
        language = _clean(html_tag["lang"])[:20]

    for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "form", "aside"]):
        tag.decompose()

    main = soup.find("main") or soup.find("article") or soup.body or soup
    # Markdown, not flattened text: headings and lists are what chunking and
    # section typing read. `_clean` collapsed all whitespace here too, so every
    # crawled page arrived as a single paragraph.
    from app.services.kb import markdown as markdown_lib

    body = markdown_lib.html_to_markdown(str(main))[:MAX_TEXT_CHARS]
    # A page whose visible text is shorter than its own description is usually a
    # shell that renders client-side, or a login wall.
    if len(body) < 200 and description:
        body = f"{description}\n\n{body}".strip()

    return {
        "title": title,
        "description": description,
        "canonical": canonical,
        "canonical_ignored": canonical_ignored,
        "content_type": content_type,
        "publication_date": published,
        "language": language,
        "content_text": body[:MAX_TEXT_CHARS],
        "parser_used": "html",
        "bytes": len(response.content or b""),
        "kind": "html",
    }


def looks_like_login(response: httpx.Response, meta: Dict[str, Any]) -> bool:
    """A protected page served as 200 that is really a sign-in screen."""
    final = str(response.url).lower()
    if any(hint in final for hint in SKIP_PATH_HINTS):
        return True
    if response.status_code in (401, 403):
        return True
    title = (meta.get("title") or "").lower()
    if any(word in title for word in ("sign in", "log in", "login", "access denied", "just a moment")):
        return True
    text = (meta.get("content_text") or "").lower()[:400]
    return "cloudflare" in text and "verify you are human" in text


# ----------------------------------------------------------------------
# Crawl
# ----------------------------------------------------------------------
def _same_scope(seed: str, candidate: str, patterns: Iterable[str]) -> bool:
    _seed_url = urlparse(seed)
    target = urlparse(candidate)
    if target.scheme not in {"http", "https"}:
        return False
    if _host(candidate) and _host(seed) and _host(seed) != _host(candidate):
        return False
    patterns = [p for p in patterns if p]
    if not patterns:
        return True
    from fnmatch import fnmatch

    return any(fnmatch(candidate, pattern) or fnmatch(target.path, pattern) for pattern in patterns)


# Path and query hints for a document served without a document extension:
# /download?id=42, /attachment/123, /files/report.ashx. These are ranked as
# documents so the per-page budget cannot starve them behind navigation.
DOCUMENT_PATH_HINTS = ("/download", "/attachment", "/uploads/", "/files/", "/media/", "/sites/default/files/")
DOCUMENT_QUERY_HINTS = ("file=", "download=", "attachment=", "doc=", "path=")


# Second-level suffixes that make "last two labels" wrong.
_TWO_PART_SUFFIXES = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "co.ke", "or.ke", "go.ke",
    "com.au", "org.au", "co.nz", "co.za", "com.br", "org.br", "co.jp",
    "com.tr", "org.tr", "co.in", "org.in", "com.pk", "org.pk",
}


def _registrable_domain(host: str) -> str:
    """Best-effort registrable domain, without a public-suffix dependency.

    ``data.unhcr.org`` and ``www.unhcr.org`` both reduce to ``unhcr.org``;
    ``as-prd-….azurewebsites.net`` stays ``azurewebsites.net``, which is what
    keeps an unrelated hosting platform from looking like the same organisation.
    """
    host = (host or "").lower().removeprefix("www.")
    if not host or host.replace(".", "").isdigit():
        return host
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    if ".".join(parts[-2:]) in _TWO_PART_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _same_org(seed: str, candidate: str) -> bool:
    """Whether a URL is served by the same organisation as the declared site."""
    try:
        return _registrable_domain(urlparse(seed).netloc) == _registrable_domain(
            urlparse(candidate).netloc
        )
    except Exception:
        return False


def _is_document_url(url: str) -> bool:
    """Whether a URL most likely names a downloadable document.

    Case-insensitive on the extension: ``REPORT.PDF`` is as much a document as
    ``report.pdf``, and servers do publish both.
    """
    parsed = urlparse(url)
    path = (parsed.path or "").lower()
    if path.endswith(DOCUMENT_EXTENSIONS):
        return True
    if any(hint in path for hint in DOCUMENT_PATH_HINTS):
        return True
    query = (parsed.query or "").lower()
    return any(hint in query for hint in DOCUMENT_QUERY_HINTS)


_GENERIC_LINK_TEXT = {
    # What a document link usually says when it does not name the document.
    "download", "downloads", "download pdf", "download file", "pdf", "doc", "docx",
    "here", "click here", "read more", "read", "more", "view", "open", "see",
    "link", "file", "attachment", "document", "details", "full report", "english",
    "en", "fr", "français", "french", "arabic", "ar",
}


def _link_label(text: Optional[str], title: Optional[str]) -> Optional[str]:
    """The best human label available for one link.

    Anchor text is usually the real label, but on a document link it is very often
    generic — "Download", "PDF", "Read more" — while the `title` attribute names
    the document. So a generic anchor text loses to a specific title, and a
    specific anchor text wins.
    """
    text = _clean(text) if text else ""
    title = _clean(title) if title else ""
    if text and text.lower().strip(" .:\u2026") not in _GENERIC_LINK_TEXT:
        return text
    if title and title.lower().strip(" .:\u2026") not in _GENERIC_LINK_TEXT:
        return title
    return text or title or None


def extract_targets(
    html: str,
    base_url: str,
    seed: str,
    patterns: Iterable[str],
    *,
    allow_offsite_documents: bool = True,
    document_hosts: Optional[Iterable[str]] = None,
    labels: Optional[Dict[str, str]] = None,
) -> Tuple[List[str], List[str], List[str]]:
    """Links in a page, split into crawlable pages and leaf documents.

    The previous version read only ``<a href>``. That misses most of the ways a
    real site references a PDF:

    * ``<iframe src>``, ``<embed src>``, ``<object data>`` — embedded viewers;
    * ``<link rel="alternate" type="application/pdf">`` and ``<source src>``;
    * documents served from another host (a data subdomain or CDN), which the
      same-netloc rule rejected outright;
    * documents that do not end in a document extension at all
      (``/download?id=42``), which only the fetch can confirm.

    Documents and pages are returned separately because they are treated
    differently: a document is a leaf to collect, a page is something to crawl.
    Documents come first in their list so a small per-page budget spends itself on
    them rather than on sibling navigation.

    ``allow_offsite_documents`` is the deliberate exception to the same-site rule:
    a PDF linked from a trusted page belongs to that source even when it is served
    from a CDN. Pages are never followed off-site.
    """
    try:
        from bs4 import BeautifulSoup
    except Exception:  # pragma: no cover
        return [], [], []

    soup = BeautifulSoup(html, "html.parser")
    documents: List[str] = []
    pages: List[str] = []
    skipped_documents: List[str] = []
    seen: set = set()

    def consider(href: Optional[str], text: Optional[str] = None) -> None:
        if not href:
            return
        raw = str(href).strip()
        if not raw or raw.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            return
        absolute = urldefrag(urljoin(base_url, raw))[0]
        # A PDF.js viewer page is a shell around a document: collect the document,
        # not the shell. Fetching the viewer yields its toolbar and no report text,
        # which is indistinguishable from a document with no content. The
        # resolution is shared with document_access.
        absolute = document_access.resolve_document_url(absolute)
        # The page's own words for this link. "Download the 2024 evaluation" is
        # what the site calls the document; the filename is an implementation
        # detail that is often a slug, a UUID or a truncated title.
        if labels is not None and text:
            cleaned = _clean(text)
            if cleaned and len(cleaned) <= 300:
                labels.setdefault(absolute, cleaned)
        if absolute in seen:
            return
        lower = absolute.lower()
        if any(lower.split("?")[0].endswith(ext) for ext in SKIP_EXTENSIONS):
            return
        if any(hint in lower for hint in SKIP_PATH_HINTS):
            return

        is_document = _is_document_url(absolute)
        in_scope = _same_scope(seed, absolute, patterns)
        if not in_scope:
            # Off-site *documents* are collected when allowed; off-site pages are
            # never followed, because that would be crawling a different site.
            host = _host(absolute)
            permitted = {
                h.strip().lower().removeprefix("www.").split(":")[0]
                for h in (document_hosts or [])
                if h
            }
            # Off-site pages are never followed. An off-site *document* is
            # collected when its host is the same organisation or explicitly
            # allowlisted; otherwise it is reported rather than silently dropped,
            # because the curator may want to allowlist that host.
            permitted_offsite_document = is_document and allow_offsite_documents and (
                _same_org(seed, absolute) or host in permitted
            )
            if not permitted_offsite_document:
                if is_document and allow_offsite_documents:
                    skipped_documents.append(absolute)
                return
        seen.add(absolute)
        target = documents if is_document else pages
        if len(target) >= MAX_LINKS:
            return
        target.append(absolute)

    for anchor in soup.find_all("a", href=True):
        # The visible label, not the href: that is what the page calls the
        # document. A generic label loses to a descriptive `title`.
        consider(
            anchor["href"],
            _link_label(anchor.get_text(" ", strip=True), anchor.get("title")),
        )
    for tag, attribute in (
        ("iframe", "src"),
        ("embed", "src"),
        ("object", "data"),
        ("source", "src"),
        ("link", "href"),
    ):
        for element in soup.find_all(tag):
            # <link> is mostly stylesheets and feeds; only keep the ones that are
            # explicitly documents.
            if tag == "link":
                rel = " ".join(element.get("rel") or []).lower()
                declared = (element.get("type") or "").lower()
                href = element.get("href") or ""
                if "pdf" not in declared and "alternate" not in rel:
                    continue
                if not (_is_document_url(href) or "pdf" in declared):
                    continue
            consider(element.get(attribute))

    return documents, pages, skipped_documents


# ----------------------------------------------------------------------
# Published interfaces (aggressive profile)
# ----------------------------------------------------------------------
def parse_feed(xml: str, base_url: str) -> List[str]:
    """Links from an RSS or Atom document.

    A feed is the site's own list of its documents, which makes it the most
    reliable route there is: no rendering, no navigation, no block. Parsed with a
    tolerant regex rather than a strict XML parser because real feeds contain
    undeclared entities and stray markup, and a feed that fails to parse would
    otherwise cost the whole channel.
    """
    out: List[str] = []
    seen: set = set()

    def add(href: str) -> None:
        href = (href or "").strip()
        if not href or href.startswith(("#", "mailto:")):
            return
        try:
            absolute = urldefrag(urljoin(base_url, href))[0]
        except Exception:
            return
        if absolute not in seen:
            seen.add(absolute)
            out.append(absolute)

    # RSS <item><link>url</link>, Atom <entry><link href="…"/>
    for item in re.findall(r"<(?:item|entry)\b.*?</(?:item|entry)>", xml, re.S | re.I):
        for match in re.findall(r"<link[^>]*href=[\"']([^\"']+)[\"']", item, re.I):
            add(match)
        for match in re.findall(r"<link[^>]*>\s*([^<\s]+)\s*</link>", item, re.I):
            add(match)
        # <guid> is often the canonical URL when <link> is missing.
        for match in re.findall(r"<guid[^>]*>\s*(https?://[^<\s]+)\s*</guid>", item, re.I):
            add(match)
    # A single <link rel="self"> outside an item is the feed, not a document.
    return out


def jsonld_document_urls(html: str, base_url: str) -> List[str]:
    """Document URLs declared in JSON-LD.

    Many sites publish a `Dataset` or `Publication` with a `contentUrl` pointing
    at the PDF, while the visible page is a JavaScript viewer. Reading the
    structured data gets the real file without rendering anything.
    """
    import json

    out: List[str] = []
    seen: set = set()

    def consider(value: Any) -> None:
        if not isinstance(value, str) or not value.startswith(("http", "/")):
            return
        try:
            absolute = urldefrag(urljoin(base_url, value))[0]
        except Exception:
            return
        if absolute not in seen and _is_document_url(absolute):
            seen.add(absolute)
            out.append(absolute)

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(node, dict):
            for key in ("contentUrl", "contentURL", "url", "embedUrl", "sameAs"):
                consider(node.get(key))
            distribution = node.get("distribution")
            if isinstance(distribution, list):
                for entry in distribution:
                    if isinstance(entry, dict):
                        consider(entry.get("contentUrl") or entry.get("url"))
            if isinstance(node.get("@graph"), list):
                for entry in node["@graph"]:
                    walk(entry, depth + 1)
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for entry in node:
                walk(entry, depth + 1)

    for block in re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        re.S | re.I,
    ):
        try:
            walk(json.loads(block.strip()))
        except Exception:  # malformed LD is common and never fatal
            continue
    return out


def extract_links(html: str, base_url: str, seed: str, patterns: Iterable[str]) -> List[str]:
    """Every in-scope URL in a page, documents first.

    Kept as the simple entry point used by callers that do not care about the
    distinction; ``extract_targets`` is what the crawler uses.
    """
    documents, pages, _skipped = extract_targets(html, base_url, seed, patterns)
    return documents + pages


# ----------------------------------------------------------------------
# robots.txt and sitemaps
# ----------------------------------------------------------------------
def refetch_document(
    url: str,
    *,
    profile: Optional[str] = None,
    crawl_delay_seconds: float = 0.0,
    cf_access_client_id: Optional[str] = None,
    cf_access_client_secret: Optional[str] = None,
    cf_token_url: Optional[str] = None,
    expect_document: bool = True,
) -> Dict[str, Any]:
    """Fetch one document again, through the same guards a crawl uses.

    Not a bare ``httpx.get``. A re-fetch is still a request to someone else's
    server, so it goes through the outbound policy (which refuses internal
    addresses), robots.txt, the site's crawl profile, its crawl-delay, and its
    Cloudflare Access credentials when the site is protected — without those a
    protected site answers 403 exactly as it would during a crawl.

    Returns ``{"content": bytes, "content_type": str, "status": int}`` on success,
    or ``{"error": str}`` with a reason an operator can act on. A robots denial is
    reported, never worked around: the file being ours to read yesterday does not
    mean the site still permits it.
    """
    from app.services.kb import fetch_policy

    target = document_access.resolve_document_url(url)
    policy = fetch_policy.for_profile(profile, base_timeout=PAGE_TIMEOUT, base_workers=WORKERS)
    headers, _auth_note = cloudflare_headers(
        cf_access_client_id, cf_access_client_secret, cf_token_url
    )
    # `expect_document` decides the Accept header, and it must match what the URL
    # actually is: asking for an HTML page with `Accept: application/pdf` is a
    # header no browser sends on navigation, and a CDN that negotiates on Accept
    # answers it with something other than the page — which then converts to
    # nothing.
    headers.update(policy.headers(document=expect_document))
    headers["User-Agent"] = USER_AGENT

    robots = load_robots(target, headers)
    if not allowed_by_robots(robots, target):
        return {"error": "robots.txt disallows this document"}

    delay = max(BASE_INTERVAL, crawl_delay_seconds or 0.0, crawl_delay(robots) or 0.0)
    if delay:
        time.sleep(delay)

    try:
        with net_guard.GuardedClient(
            timeout=policy.timeout, headers=headers, http2=policy.http2
        ) as client:
            response = client.get(target)
    except net_guard.BlockedDestination as exc:
        return {"error": f"refused by outbound policy: {exc}"[:200]}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"[:200]}

    if response.status_code >= 400:
        return {"error": f"HTTP {response.status_code}"}
    return {
        "content": response.content or b"",
        "content_type": _content_type(response, target),
        "status": response.status_code,
    }


def load_robots(seed_url: str, headers: Dict[str, str]) -> Dict[str, Any]:
    """Fetch and parse robots.txt.

    Returns the parser (or None), any ``Sitemap:`` lines it declares, and a note
    when it could not be read. Unreadable robots is treated as *allowed*: a
    missing file means the site publishes no restrictions, and a site that
    blocks robots.txt with an error should not silently become uncrawlable.
    """
    from urllib.parse import urlparse
    from urllib.robotparser import RobotFileParser

    parsed = urlparse(seed_url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    parser = RobotFileParser()
    sitemaps: List[str] = []
    note = None

    try:
        with net_guard.GuardedClient(timeout=PAGE_TIMEOUT, headers=headers) as client:
            response = client.get(robots_url)
        if response.status_code == 200:
            body = response.text
            parser.parse(body.splitlines())
            for line in body.splitlines():
                if line.lower().startswith("sitemap:"):
                    sitemap = line.split(":", 1)[1].strip()
                    if sitemap:
                        sitemaps.append(sitemap)
        elif response.status_code in (401, 403):
            note = f"robots.txt returned HTTP {response.status_code}"
            parser = None
        else:
            parser = None
    except Exception as exc:
        note = f"robots.txt unreadable: {type(exc).__name__}"
        parser = None

    return {"parser": parser, "sitemaps": sitemaps, "url": robots_url, "note": note}


def allowed_by_robots(robots: Dict[str, Any], url: str) -> bool:
    if not RESPECT_ROBOTS:
        return True
    parser = robots.get("parser")
    if parser is None:
        return True
    try:
        return parser.can_fetch(USER_AGENT, url)
    except Exception:
        return True


def crawl_delay(robots: Dict[str, Any]) -> float:
    """``Crawl-delay`` from robots.txt, clamped to something usable."""
    parser = robots.get("parser")
    if parser is None:
        return 0.0
    try:
        declared = parser.crawl_delay(USER_AGENT)
    except Exception:
        declared = None
    if not declared:
        return 0.0
    try:
        return max(0.0, min(float(declared), 10.0))
    except Exception:
        return 0.0


def _decode_sitemap(content: bytes) -> str:
    if content[:2] == b"\x1f\x8b":
        import gzip

        try:
            return gzip.decompress(content).decode("utf-8", errors="replace")
        except Exception:
            return ""
    return content.decode("utf-8", errors="replace")


def parse_sitemap(xml: str) -> Tuple[List[str], List[str]]:
    """URLs and child sitemaps declared by one sitemap document.

    The root element decides the meaning of ``<loc>``: ``<urlset>`` lists pages,
    ``<sitemapindex>`` lists other sitemaps. Reading it instead of guessing from
    nesting is what keeps a sitemap index from being ingested as a page.
    """
    import xml.etree.ElementTree as ET

    if not xml.strip():
        return [], []
    try:
        root = ET.fromstring(xml)
    except Exception:
        # Servers sometimes answer with an HTML error page and an XML type.
        return [], []

    def local(tag: str) -> str:
        return tag.split("}", 1)[1] if "}" in tag else tag

    root_name = local(root.tag)
    locations: List[str] = []
    for element in root.iter():
        if local(element.tag) == "loc" and element.text:
            value = element.text.strip()
            if value and value not in locations:
                locations.append(value)

    if root_name == "sitemapindex":
        return [], locations
    return locations, []


def sitemap_candidates(seed_url: str, robots: Dict[str, Any], headers: Dict[str, str]) -> List[str]:
    """Every URL listed by the site's sitemaps, seeded from robots and the root."""
    from urllib.parse import urlparse

    parsed = urlparse(seed_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    seeds: List[str] = list(robots.get("sitemaps") or [])
    seeds += [f"{origin}/sitemap.xml", f"{origin}/sitemap_index.xml"]

    seen_sitemaps: set = set()
    urls: List[str] = []
    queue = [sitemap for sitemap in dict.fromkeys(seeds) if sitemap]
    read = 0

    while queue and read < MAX_SITEMAPS and len(urls) < MAX_SITEMAP_URLS:
        sitemap_url = queue.pop(0)
        if sitemap_url in seen_sitemaps:
            continue
        seen_sitemaps.add(sitemap_url)
        try:
            with net_guard.GuardedClient(timeout=PAGE_TIMEOUT, headers=headers) as client:
                response = client.get(sitemap_url)
            if response.status_code != 200:
                continue
        except Exception:
            continue
        read += 1
        found, children = parse_sitemap(_decode_sitemap(response.content or b""))
        # ``<loc>`` is absolute in the spec, but real sitemaps carry relative
        # paths; resolving against the sitemap's own URL is what makes them
        # fetchable rather than silently dropped.
        for url in found:
            absolute = urljoin(sitemap_url, url)
            if absolute not in urls:
                urls.append(absolute)
        for child in children:
            absolute = urljoin(sitemap_url, child)
            if absolute not in seen_sitemaps and len(queue) + read < MAX_SITEMAPS * 2:
                queue.append(absolute)

    return urls[:MAX_SITEMAP_URLS]


def discover(
    site_url: str,
    *,
    scope: Optional[Dict[str, Any]] = None,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    token_url: Optional[str] = None,
    max_fetches: Optional[int] = None,
    max_depth: Optional[int] = None,
    resume_state: Optional[Dict[str, Any]] = None,
    deadline_seconds: Optional[float] = None,
    profile: Optional[str] = None,
) -> Dict[str, Any]:
    """Fetch a reference site and return candidate documents with metadata.

    Two queues, not one. **Pages** are crawled breadth-first and bounded by depth.
    **Documents** are leaves: collected from any fetched page at any depth, and
    drained before more pages are fetched, because a curator declared the site in
    order to get its documents.

    That distinction is the fix for "PDFs referenced in the page and all sub pages
    are not found": a document linked from a page at the depth limit used to be
    pushed at depth+1 and never fetched, so discovery was silently limited to the
    first two levels of pages.

    Returns ``{"candidates": [...], "report": {...}}``; the report explains a run
    that produced nothing.
    """
    scope = scope or {}
    patterns = scope.get("url_patterns") or []
    limit = max(1, min(int(max_fetches or MAX_FETCHES), MAX_FETCHES))
    depth_limit = max(0, min(int(MAX_DEPTH if max_depth is None else max_depth), MAX_DEPTH))
    document_hosts = list(scope.get("document_hosts") or [])
    allow_offsite_documents = bool(scope.get("allow_offsite_documents", True))

    requested_seed = site_url
    site_url = document_access.resolve_document_url(site_url)

    policy = fetch_policy.for_profile(profile, base_timeout=PAGE_TIMEOUT, base_workers=WORKERS)
    base_headers, auth_note = cloudflare_headers(client_id, client_secret, token_url)
    base_headers["User-Agent"] = USER_AGENT

    report: Dict[str, Any] = {
        "seed": site_url,
        "auth": auth_note,
        "fetched": 0,
        "skipped": 0,
        "blocked": 0,
        "throttled": 0,
        "rate_limited": 0,
        "robots_denied": 0,
        "offsite_redirects": 0,
        "offsite_documents_skipped": 0,
        # A viewer URL resolves once at the seed and once per fetch; the counter
        # tells an operator that the site served shells rather than documents.
        "viewer_unwrapped": 1 if requested_seed != site_url else 0,
        # What this run was allowed to try. An operator seeing "blocked" needs to
        # know whether the aggressive ladder was even switched on.
        "profile": policy.describe(),
        "depth": depth_limit,
        "errors": [],
        "started_at": _now_iso(),
    }
    candidates: List[Dict[str, Any]] = []

    if requested_seed != site_url:
        report["seed_viewer_url"] = requested_seed

    robots = load_robots(site_url, base_headers)
    report["robots"] = {
        "url": robots["url"],
        "found": robots["parser"] is not None,
        "sitemaps": robots["sitemaps"],
        "note": robots["note"],
        "crawl_delay": crawl_delay(robots),
    }

    # Pace every request. The floor comes from robots.txt when the site states
    # one, otherwise from KB_DISCOVERY_MIN_INTERVAL; a 429 slows it further.
    pacer = Pacer(
        min_interval=max(BASE_INTERVAL, report["robots"]["crawl_delay"]),
        max_interval=MAX_INTERVAL,
    )
    report["pacing"] = {"initial_interval": pacer.interval}

    # One client for the whole run when the profile asks for it, so cookies and
    # the connection pool survive between requests. A per-request client drops a
    # session cookie the site set on the seed and re-earns the same block on every
    # page. httpx clients are safe to share across the worker threads.
    shared_client: Optional[net_guard.GuardedClient] = None
    if policy.persistent_client:
        shared_client = net_guard.GuardedClient(
            timeout=policy.timeout,
            headers=policy.headers(),
            http2=policy.http2,
        )

    from contextlib import contextmanager

    @contextmanager
    def site_client(referer: Optional[str] = None, *, document: bool = False):
        if shared_client is not None:
            # Headers are per-request here: the referer differs by page, and the
            # shared client's defaults cannot express that.
            yield _HeaderOverride(shared_client, policy.headers(referer=referer, document=document))
            return
        with net_guard.GuardedClient(
            timeout=policy.timeout,
            headers=policy.headers(referer=referer, document=document),
            http2=policy.http2,
        ) as client:
            yield client

    try:
        with site_client() as client:
            seed_response = client.get(site_url)
    except net_guard.BlockedDestination as exc:
        # A URL the outbound policy refuses is not an ordinary network failure:
        # say so, because the operator's fix is different (the URL points at an
        # internal address; the network is not down).
        report["blocked"] += 1
        report["errors"].append(f"refused by outbound policy: {exc}"[:300])
        report["finished_at"] = _now_iso()
        return {"candidates": [], "report": report}
    except Exception as exc:
        report["errors"].append(f"seed unreachable: {type(exc).__name__}: {exc}"[:200])
        report["finished_at"] = _now_iso()
        return {"candidates": [], "report": report}

    report["seed_status"] = seed_response.status_code
    seed_block = document_access.classify_block(
        seed_response.status_code, seed_response.headers, seed_response.text
    )
    if seed_block:
        report["blocked"] += 1
        report["block"] = seed_block
        report["errors"].append(f"seed: {seed_block['reason']}. {seed_block['remedy']}")
    if seed_response.status_code >= 400:
        if not seed_block:
            # A classified block already says why; the bare status would be noise.
            report["errors"].append(f"seed returned HTTP {seed_response.status_code}")
        report["finished_at"] = _now_iso()
        return {"candidates": [], "report": report}

    seed_final = str(seed_response.url)
    if not same_site(seed_final, site_url):
        report["redirect_off_site"] = {"from": site_url, "to": seed_final}
        report["errors"].append(
            f"seed redirected to a different site: {seed_final}. "
            "Check that the reference URL is the one you meant."
        )

    seen_urls: set = set()
    queued_pages: set = set()
    queued_documents: set = set()
    page_frontier: List[Tuple[str, int]] = []
    document_queue: List[str] = []
    # Which page linked to each queued URL. An aggressive crawl sends it as the
    # Referer, which is both what a browser does and the difference between a
    # hotlink-blocked CDN answering 403 or 200.
    referer_for: Dict[str, str] = {}
    transient_retry_done: Dict[str, bool] = {}
    # url -> the anchor text the page used for it. Filled by `absorb` as pages
    # are read, consumed when the document is fetched.
    link_labels: Dict[str, str] = {}

    def queue_page(url: str, depth: int) -> None:
        clean = document_access.resolve_document_url(urldefrag(url)[0])
        if clean in seen_urls or clean in queued_pages:
            return
        if not _same_scope(site_url, clean, patterns):
            return
        if not allowed_by_robots(robots, clean):
            report["robots_denied"] += 1
            return
        queued_pages.add(clean)
        page_frontier.append((clean, depth))

    def queue_document(url: str) -> None:
        clean = document_access.resolve_document_url(urldefrag(url)[0])
        if clean in seen_urls or clean in queued_documents:
            return
        if not allowed_by_robots(robots, clean):
            report["robots_denied"] += 1
            return
        queued_documents.add(clean)
        document_queue.append(clean)

    def absorb(html: str, page_url: str, depth: int) -> None:
        documents, pages, skipped_documents = extract_targets(
            html,
            page_url,
            site_url,
            patterns,
            allow_offsite_documents=allow_offsite_documents,
            document_hosts=document_hosts,
            # The page's own link text, collected as the page is read so the
            # label is available when the document is fetched later.
            labels=link_labels,
        )
        for document in documents:
            referer_for.setdefault(document, page_url)
            queue_document(document)
        for skipped in skipped_documents:
            report["offsite_documents_skipped"] += 1
            report["errors"].append(
                f"{skipped} is served from another host; add that host to the site's "
                "document allowlist to collect it"
            )
        if depth < depth_limit:
            for page in pages:
                referer_for.setdefault(page, page_url)
                queue_page(page, depth + 1)

    seen_urls.add(seed_final)
    seed_meta = extract_metadata(seed_response, seed_final)
    if looks_like_login(seed_response, seed_meta):
        report["blocked"] += 1
        report["errors"].append(
            "seed served a sign-in or challenge page. Configure Cloudflare Access credentials."
        )
    elif seed_meta.get("content_text") and not resume_state:
        candidates.append(
            {
                "title": seed_meta.get("title") or site_url,
                "url": seed_final,
                "canonical_url": seed_meta.get("canonical") or site_url,
                "snippet": seed_meta.get("description"),
                "content_type": seed_meta.get("content_type"),
                "publication_date": seed_meta.get("publication_date"),
                "content_text": seed_meta["content_text"],
                "content_hash": hashlib.sha256(seed_meta["content_text"].encode("utf-8")).hexdigest(),
                "language": seed_meta.get("language"),
                "crawl_metadata": {
                    "depth": 0,
                    "fetched_at": _now_iso(),
                    "bytes": seed_meta.get("bytes"),
                    "kind": seed_meta.get("kind"),
                    "extraction_note": seed_meta.get("extraction_note"),
                    "parser_used": seed_meta.get("parser_used"),
                    "canonical_ignored": seed_meta.get("canonical_ignored"),
                },
            }
        )
        report["fetched"] += 1

    if resume_state:
        # Continue a previous chunk. The frontier is restored rather than rebuilt:
        # re-crawling from the seed would refetch every page on a large site and
        # could never finish, which is what made the synchronous run unusable.
        for entry in resume_state.get("seen") or []:
            seen_urls.add(entry)
        for url, depth in resume_state.get("pages") or []:
            queued_pages.add(url)
            page_frontier.append((url, depth))
        for url in resume_state.get("documents") or []:
            queued_documents.add(url)
            document_queue.append(url)
        report["resumed"] = True
        report["resumed_pages"] = len(page_frontier)
        report["resumed_documents"] = len(document_queue)
        if not (seed_meta.get("content_text") or "").strip():
            # A resumed chunk does not need to re-register the seed page.
            pass
    else:
        if (seed_meta.get("content_type") or "").startswith("text/html"):
            absorb(seed_response.text, seed_final, 0)

        sitemap_urls = sitemap_candidates(site_url, robots, base_headers)
        report["sitemap_urls"] = len(sitemap_urls)
        for url in sitemap_urls:
            if _is_document_url(url):
                queue_document(url)
            elif depth_limit >= 1:
                queue_page(url, 1)

        if policy.mine_published_interfaces:
            # Ask the way the site advertises before fighting the front door.
            # Both channels are cheap (a 404 costs one request) and neither is an
            # error worth reporting when absent.
            if (seed_meta.get("content_type") or "").startswith("text/html"):
                declared = jsonld_document_urls(seed_response.text, seed_final)
                if declared:
                    report["jsonld_documents"] = len(declared)
                    for url in declared:
                        referer_for.setdefault(url, seed_final)
                        queue_document(url)

            feed_found = 0
            feed_links = 0
            for feed_path in fetch_policy.feed_paths():
                feed_url = urljoin(site_url, feed_path)
                if not allowed_by_robots(robots, feed_url):
                    continue
                try:
                    pacer.wait()
                    with site_client(referer=site_url) as client:
                        response = client.get(feed_url)
                except Exception:
                    continue
                if response.status_code != 200:
                    continue
                content_type = (response.headers.get("content-type") or "").lower()
                body = response.text or ""
                if "xml" not in content_type and not body.lstrip().startswith("<?xml") and "<rss" not in body[:400].lower():
                    continue
                entries = parse_feed(body, feed_url)
                if not entries:
                    continue
                feed_found += 1
                report.setdefault("feeds", []).append(feed_url)
                for entry in entries:
                    if _same_scope(site_url, entry, patterns):
                        referer_for.setdefault(entry, feed_url)
                        if _is_document_url(entry):
                            queue_document(entry)
                        elif depth_limit >= 1:
                            queue_page(entry, 1)
                        feed_links += 1
            if feed_found:
                report["feeds_found"] = feed_found
                report["feed_links"] = feed_links

    report["documents_queued"] = len(document_queue)
    report["pages_queued"] = len(page_frontier)
    report["links_found"] = len(document_queue) + len(page_frontier)

    # A wall-clock budget for the whole run, enforced per request. Checking it
    # only between batches is not enough: a batch of four requests, each retrying
    # a rate-limited site, overshoots by minutes — measured at 6m for a 120s budget.
    deadline = time.monotonic() + (deadline_seconds or TIME_BUDGET)

    def fetch(url: str, depth: int, expect_document: bool) -> Optional[Dict[str, Any]]:
        requested = url
        resolved = document_access.resolve_document_url(url)
        if resolved != url:
            report["viewer_unwrapped"] = (report.get("viewer_unwrapped") or 0) + 1
            url = resolved
        response = None
        for attempt in range(RATE_LIMIT_RETRIES + 1 + (1 if policy.retry_on_transient_block else 0)):
            if time.monotonic() >= deadline:
                return {"__deadline": True, "__url": url}
            pacer.wait()
            try:
                with site_client(
                    referer=referer_for.get(url),
                    document=expect_document or _is_document_url(url),
                ) as client:
                    response = client.get(url)
            except Exception as exc:
                return {"__error": f"{type(exc).__name__}: {exc}"[:160], "__url": url}

            # A 403 on an aggressive crawl is retried once with a fresh session.
            # A stale or poisoned cookie from an earlier page is a real cause of
            # a spurious 403, and clearing it is what a browser does when you
            # open a private window. A genuine block survives this, which is how
            # we tell the two apart.
            if (
                response.status_code == 403
                and policy.retry_on_transient_block
                and attempt == 0
                and not transient_retry_done.get(url)
            ):
                transient_retry_done[url] = True
                report["block_retries"] = (report.get("block_retries") or 0) + 1
                if shared_client is not None:
                    try:
                        shared_client.cookies.clear()
                    except Exception:  # noqa: BLE001 - a jar without clear is harmless
                        pass
                continue

            if response.status_code not in (429, 503):
                pacer.relax()
                break

            # Rate limited. Slow the whole crawl, not just this request, and
            # retry while the site's Retry-After gives us a sane wait.
            wait_for = _retry_after(response)
            new_interval = pacer.penalise(wait_for)
            report["rate_limited"] = (report.get("rate_limited") or 0) + 1
            if attempt >= RATE_LIMIT_RETRIES:
                break
            if wait_for and wait_for > MAX_RETRY_WAIT:
                break
            pause = wait_for if wait_for else min(new_interval, 2.0)
            if time.monotonic() + pause >= deadline:
                break
            time.sleep(pause)

        if response is None:
            return {"__error": "no response", "__url": url}
        if response.status_code == 429 or response.status_code == 503:
            return {"__throttled": response.status_code, "__url": url}
        if response.status_code >= 400:
            return {"__blocked": response.status_code, "__url": url}

        final_url = str(response.url)
        if not same_site(final_url, site_url) and not expect_document:
            return {"__offsite": final_url, "__url": url}
        if not same_site(final_url, site_url) and expect_document:
            host = _host(final_url)
            permitted = {
                h.strip().lower().removeprefix("www.").split(":")[0]
                for h in document_hosts
                if h
            }
            if not (_same_org(site_url, final_url) or host in permitted):
                return {"__offsite_document": final_url, "__url": url}

        meta = extract_metadata(response, final_url)
        if looks_like_login(response, meta):
            block = document_access.classify_block(
                response.status_code, response.headers, response.text
            )
            return {"__login": True, "__url": url, "__block": block}

        body = meta.get("content_text") or ""
        is_html = (meta.get("content_type") or "").startswith("text/html")
        filename = url.rsplit("/", 1)[-1]
        # The page's anchor text, when the document was reached from a link. A
        # PDF usually has no title of its own (no <title>, no document metadata),
        # so without this the registry shows "report-final-v3-2.pdf" where the
        # site said "Kenya WASH evaluation 2024".
        label = link_labels.get(url) or link_labels.get(final_url)
        title = meta.get("title") or (label if label and not is_html else None) or filename
        return {
            "__html": response.text if is_html else "",
            "url": final_url,
            "requested_url": requested,
            "depth": depth,
            "title": title,
            # Kept even when it is not the title, so "open the original" can show
            # the page's own words for the file next to the URL.
            "link_text": label,
            "canonical_url": meta.get("canonical") or url,
            "snippet": meta.get("description"),
            "content_type": meta.get("content_type"),
            "publication_date": meta.get("publication_date"),
            "content_text": body,
            "language": meta.get("language"),
            "content_hash": hashlib.sha256(
                (body or "").encode("utf-8") if body else (response.content or b"")
            ).hexdigest(),
            "crawl_metadata": {
                "depth": depth,
                "fetched_at": _now_iso(),
                "bytes": meta.get("bytes"),
                "kind": meta.get("kind"),
                "http_status": response.status_code,
                "extraction_note": meta.get("extraction_note"),
                "parser_used": meta.get("parser_used"),
                "canonical_ignored": meta.get("canonical_ignored"),
                # The page's own label for the file, and the name it was served
                # under. Both are shown when a curator opens the original.
                "link_text": label,
                "original_filename": None if is_html else filename,
            },
        }

    def harvest(results) -> None:
        for future, (url, depth, _expect) in results:
            seen_urls.add(url)
            result = future.result()
            if result is None:
                report["skipped"] += 1
                continue
            if "__error" in result:
                report["errors"].append(f"{result['__url']}: {result['__error']}")
                continue
            if "__deadline" in result:
                report["truncated"] = True
                report["truncated_reason"] = f"time budget of {int(TIME_BUDGET)}s reached"
                continue
            if "__throttled" in result:
                report["throttled"] = (report.get("throttled") or 0) + 1
                continue
            if "__blocked" in result:
                report["blocked"] += 1
                report["errors"].append(f"{result['__url']}: HTTP {result['__blocked']}")
                continue
            if "__login" in result:
                report["blocked"] += 1
                block = result.get("__block")
                if block:
                    report["errors"].append(
                        f"{result['__url']}: {block['reason']}. {block['remedy']}"
                    )
                continue
            if "__offsite" in result:
                report["offsite_redirects"] = (report.get("offsite_redirects") or 0) + 1
                report["errors"].append(
                    f"{result['__url']} redirected off this site to {result['__offsite']}; skipped"
                )
                continue
            if "__offsite_document" in result:
                # Not an error in the crawl, but the curator should know a linked
                # document was not collected and on which host it lives.
                report["offsite_documents_skipped"] += 1
                report["errors"].append(
                    f"{result['__url']} is served from another host "
                    f"({result['__offsite_document']}); add that host to the document allowlist to collect it"
                )
                continue
            report["fetched"] += 1
            html = result.pop("__html", "")
            candidates.append(result)
            if html:
                absorb(html, result["url"], result.get("depth", depth))

    # Documents drain first; pages advance by level. A page at the depth limit
    # still contributes its documents, because ``absorb`` runs on every fetch.
    level = 1
    while report["fetched"] < limit:
        if time.monotonic() >= deadline:
            # Stop predictably. What was queued is reported, and the next run
            # resumes: documents already collected are deduplicated by hash, so
            # repeated runs make progress instead of redoing work.
            report["truncated"] = True
            report["truncated_reason"] = f"time budget of {int(deadline_seconds or TIME_BUDGET)}s reached"
            break
        budget = max(1, limit - report["fetched"])
        batch: List[Tuple[str, int, bool]] = []

        while document_queue and len(batch) < budget:
            batch.append((document_queue.pop(0), 0, True))

        if len(batch) < budget:
            current = [item for item in page_frontier if item[1] == level]
            page_frontier = [item for item in page_frontier if item[1] != level]
            for url, depth in current:
                if len(batch) >= budget:
                    page_frontier.append((url, depth))
                    continue
                batch.append((url, depth, False))

        if not batch:
            deeper = sorted({depth for _, depth in page_frontier})
            if not deeper:
                break
            level = deeper[0]
            continue

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {
                pool.submit(fetch, url, depth, is_document): (url, depth, is_document)
                for url, depth, is_document in batch
            }
            harvest([(future, futures[future]) for future in as_completed(futures)])

    report["document_candidates"] = sum(
        1
        for candidate in candidates
        if (candidate.get("content_type") or "").lower().startswith("application/pdf")
        or str(candidate.get("url", "")).lower().split("?")[0].endswith(DOCUMENT_EXTENSIONS)
    )
    report["pacing"]["final_interval"] = pacer.interval

    # Both budgets can end a chunk, so truncation is decided before the frontier
    # is handed back. Getting this order wrong meant a fetch-capped run returned
    # no resume state, and the chunked job restarted from the seed every time.
    if report["fetched"] >= limit:
        report["truncated"] = True
        report["truncated_reason"] = f"fetch budget of {limit} reached"

    # Hand the remaining work back so the next chunk continues instead of
    # restarting. Bounded so a pathological site cannot grow the row without limit.
    if report.get("truncated"):
        remaining_pages = page_frontier[:500]
        remaining_documents = document_queue[:500]
        report["resume_state"] = {
            "pages": [[url, depth] for url, depth in remaining_pages],
            "documents": remaining_documents,
            "seen": sorted(seen_urls)[:2000],
        }
        report["remaining"] = len(page_frontier) + len(document_queue)
    else:
        report["remaining"] = 0

    report["finished_at"] = _now_iso()
    report["candidates"] = len(candidates)
    report["frontier_remaining"] = len(page_frontier) + len(document_queue)
    return {"candidates": candidates, "report": report}
