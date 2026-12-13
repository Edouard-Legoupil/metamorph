"""Decide whether something the crawler found is a document at all.

Why this exists
---------------
Discovery is deliberately permissive: it queues anything that might be a
document and lets a curator decide. That is right for a crawl and wrong for a
knowledge base, because the registry had 800 candidates of which many were not
documents:

* 22 RSS feeds, stored because ``.xml`` is in ``DOCUMENT_EXTENSIONS`` — a feed
  is a list of links, and its "text" is every entry concatenated;
* 188 ReliefWeb ``/country/*`` index pages, 25 ``/organization/*`` pages and a
  set of site-chrome pages (``About``, ``Contact``, ``Terms & Conditions``,
  ``Accessibility``, ``Location Maps``);
* a "JavaScript is disabled" error page.

Ingesting them is not harmless. Each becomes a node source, a chunk, an
embedding and a mention of every country it happens to list, so one navigation
page manufactures hundreds of false "the corpus talks about X" signals.

The gate is stated as rules so it can be applied in three places — before
queueing (a crawl stays small), at admission (a candidate never becomes
ingested) and retroactively (a cleanup script), all with the same meaning.

What it is not
--------------
It does not judge relevance. A one-page advisory note about Kenya is a document;
a 200-page manual about nothing in the ontology is a document too. The gate is
about *form*, and relevance is the curator's job.
"""

from __future__ import annotations

import re
from typing import Dict, Optional
from urllib.parse import urlparse

# Content types that are never a document, whatever the extension says.
#
# ``text/xml`` used to be here and does not belong: it means "this is XML",
# not "this is a feed". UNHCR serves its IATI record files as ``text/xml``
# (``files.unhcr.org/en/reporting/unhcr-activities-2025-reloaded.xml``), and the
# rebuild rejected both of them — deleting 8,956 chunks of the only structured
# programme data in the corpus. Measured on the same registry: all 22 real feeds
# arrive as ``application/rss+xml``, and the path suffixes below catch a feed
# served under the wrong type. So the dialect in the content type is the feed
# signal; a generic XML type is not.
FEED_CONTENT_TYPES = (
    "application/rss+xml",
    "application/atom+xml",
    "application/rdf+xml",
)

FEED_PATH_SUFFIXES = (
    "/rss.xml", "/rss", "/feed", "/feed.xml", "/atom.xml", "/feeds",
    "/sitemap.xml", "/sitemap_index.xml", "/rss.xml/",
)

# Paths on a content site that are navigation, taxonomies or account plumbing.
# Matched against the parsed path, so a query string cannot smuggle one through.
CHROME_PATH_PREFIXES = (
    "/country/", "/countries/", "/organization/", "/organizations/",
    "/organisation/", "/organisations/", "/where/", "/region/", "/regions/",
    "/tags/", "/tag/", "/topics/", "/taxonomy", "/location-maps", "/rss",
    "/jobs/", "/job/", "/careers", "/login", "/signin", "/sign-in",
    "/register", "/account", "/search", "/advanced-search",
)

CHROME_PATH_EXACT = {
    "/", "/about", "/about-us", "/aboutus", "/contact", "/contact-us",
    "/help", "/faq", "/terms", "/terms-conditions", "/terms-and-conditions",
    "/privacy", "/privacy-policy", "/accessibility", "/legal", "/cookies",
    "/disasters", "/disasters/", "/updates", "/updates/", "/news",
    "/news-stories", "/blog", "/blogpost", "/#", "/sitemap", "/robots.txt",
}

# A page whose title is exactly one of these is an index, not a document.
_INDEX_TITLES = {
    "updates", "disasters", "news", "reports", "jobs", "maps", "location maps",
    "about", "about us", "about reliefweb", "contact", "help", "faq",
    "terms & conditions", "terms and conditions", "terms", "privacy",
    "privacy policy", "accessibility", "humanitarian terms", "taxonomy",
    "data", "countries", "organizations", "organisations", "regions",
    "home", "search", "advanced search", "login", "sign in", "register",
    "javascript is disabled",
}

# Only a page with essentially no text is rejected on length. A map PDF with a
# title and a legend, or a one-paragraph advisory note, is a real document and
# may hold the only mention of a place in the corpus — measured, and the reason
# this threshold is 150 and not 400.
MIN_DOCUMENT_CHARS = 150

# A listing page that names the country in its title, with a menu of links and
# little else. "Channel Islands" with 17 characters is the extreme case.
REGION_INDEX_MAX_CHARS = 900

_WHITESPACE = re.compile(r"\s+")
_MARKDOWN_LINKS = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_WORDS = re.compile(r"\S+")
_SINGLE_LETTER = re.compile(r"(?<![\w])[A-Za-z](?![\w])")
_RTL_CHARS = re.compile(r"[\u0600-\u06FF\u0590-\u05FF]")
_ARABIC_FUNCTION = re.compile(
    r"(?<![\u0600-\u06FF])(من|في|إلى|على|التي|الذي|عن|أن|هذا|هذه)(?![\u0600-\u06FF])"
)
_MOJIBAKE = ("Ã", "â€", "ï»¿")


def conversion_quality(text: str) -> tuple:
    """A ranking key for two conversions of the same source file.

    The same upload was converted twice in production by two pipelines, and
    neither is uniformly better. The failures are specific and detectable:

    * **Reversed right-to-left text.** One pipeline emitted Arabic with the
      letters reversed — the text is the same length, reads as gibberish, and
      contains none of the Arabic function words (من، في، على) that real Arabic
      is full of. Length alone chose it, which is how this was found.
    * **Letter-spaced text.** A PDF with a broken font map converts to
      "A e n o n" instead of "Aenon", so every token is wrong.
    * **Mojibake**, from a mis-declared character set.

    Ordered so the first element dominates: script integrity, then token
    integrity, then length. Returned as a tuple so a plain ``max()`` picks the
    better conversion and prints the reason in a report.
    """
    body = text or ""
    words = _WORDS.findall(body)
    word_count = max(1, len(words))
    single_ratio = len(_SINGLE_LETTER.findall(body)) / word_count
    rtl_chars = len(_RTL_CHARS.findall(body))

    script_ok = 1
    if rtl_chars > 200:
        # Measured on real conversions: intact Arabic is about 10% function
        # words by count, and reversed Arabic is under 0.5% — the few matches
        # are coincidental letter sequences inside reversed words. A ratio
        # separates them; a presence test does not, which is how a reversed
        # document was chosen as "better" on length alone.
        function_ratio = len(_ARABIC_FUNCTION.findall(body)) / word_count
        if function_ratio < 0.02:
            script_ok = 0
    mojibake = sum(body.count(marker) for marker in _MOJIBAKE)

    # Higher is better: intact script, few broken tokens, no mojibake, more text.
    return (script_ok, -round(single_ratio, 4), -mojibake, len(body))


def _path(url: str) -> str:
    try:
        return (urlparse(url or "").path or "").lower()
    except ValueError:
        return ""


def _prose(text: str) -> str:
    """The text with link syntax removed, for length and shape judgements."""
    stripped = _MARKDOWN_LINKS.sub(r"\1", text or "")
    return _WHITESPACE.sub(" ", stripped).strip()


def link_density(text: str) -> float:
    """Share of the *visible* text that sits inside a markdown link.

    A listing page is mostly link text; an article is mostly prose with a few
    links. Measured against the visible text, not the raw markdown: counting the
    ``(/url)`` part as prose made a pure link list look like 13% links.
    """
    raw = text or ""
    if not raw.strip():
        return 1.0
    visible = _WHITESPACE.sub(" ", _MARKDOWN_LINKS.sub(r"\1", raw)).strip()
    if not visible:
        return 1.0
    linked = sum(len(match.group(1)) for match in _MARKDOWN_LINKS.finditer(raw))
    return round(min(1.0, linked / max(1, len(visible))), 3)


def classify(
    *,
    content_type: Optional[str],
    url: Optional[str],
    title: Optional[str],
    text: Optional[str],
) -> Dict[str, object]:
    """Whether this is a document, and why not when it is not.

    Returns ``{"is_document": bool, "reason": str, "signals": {...}}``. The reason
    is a sentence a curator can read in the registry; the signals are what the
    decision was made from.
    """
    content_type = (content_type or "").lower().strip()
    body = text or ""
    prose = _prose(body)
    path = _path(url or "")
    title_key = _WHITESPACE.sub(" ", (title or "").strip()).lower()

    signals = {
        "chars": len(prose),
        "link_density": link_density(body),
        "path": path,
        "content_type": content_type,
    }

    def verdict(ok: bool, reason: str) -> Dict[str, object]:
        return {"is_document": ok, "reason": reason, "signals": signals}

    if any(feed in content_type for feed in FEED_CONTENT_TYPES):
        return verdict(False, "a feed (RSS/Atom), not a document")
    if path.endswith(FEED_PATH_SUFFIXES) or "/rss.xml" in path or "/sitemap" in path:
        return verdict(False, "a feed or sitemap, not a document")
    if path in CHROME_PATH_EXACT:
        return verdict(False, "a site page (navigation), not a document")
    if any(path.startswith(prefix) for prefix in CHROME_PATH_PREFIXES):
        return verdict(False, "a listing page, not a document")
    if title_key in _INDEX_TITLES:
        return verdict(False, "an index or site page, not a document")

    if len(prose) < MIN_DOCUMENT_CHARS:
        return verdict(False, f"no text extracted ({len(prose)} chars)")
    # Mostly links *and* short: a listing. A long article with many links is
    # still an article, so length gates the signal.
    if len(prose) < 4000 and signals["link_density"] >= 0.6:
        return verdict(False, "mostly links (a listing page), not a document")

    return verdict(True, "")


def is_document(**kwargs) -> bool:
    return bool(classify(**kwargs)["is_document"])
