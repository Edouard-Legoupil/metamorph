"""How hard a crawl tries, and what it refuses to do.

A site can be unreachable for three quite different reasons, and conflating them
is how an operator ends up "fixing" a credential for a bot challenge or adding a
CAPTCHA solver to a site that only wanted a browser-shaped request:

* **The request looked like a script.** Many WAFs answer 403 to a client whose
  headers contradict each other — a Chrome ``User-Agent`` with no
  ``sec-ch-ua``, no ``Sec-Fetch-*``, and a language list that says ``en-US`` while
  the ``Accept`` header says ``*/*``. Presenting a *coherent* request is not
  evasion; it is asking properly.
* **The content is behind a published interface.** Feeds, sitemaps, JSON-LD and
  oEmbed are how a site says "here are my documents". Using them is both more
  reliable and lighter than parsing rendered HTML.
* **The site is refusing automated access on purpose.** That is what a Cloudflare
  bot challenge is. Nothing here defeats it and nothing here should.

Profiles
--------
``polite`` (default)
    One clear identity, ``robots.txt`` respected, low concurrency. The right
    choice for a site you do not control and have no agreement with.

``standard``
    Polite, plus a coherent browser header set and session cookies within a run.
    Fixes the "403 for looking like a script" case without changing load.

``aggressive``
    Per-site opt-in. Everything in ``standard``, plus: one persistent connection
    pool with HTTP/2, a referer chain from the linking page, higher concurrency
    and a longer timeout, retry on a transient 403, and the published interfaces
    (feeds, sitemaps, JSON-LD) mined *first* — because the reliable way to get a
    site's documents is to ask the way it advertises, not to fight the front
    door. If ``curl_cffi`` is installed, its TLS fingerprint impersonation is used
    so the handshake matches the headers we claim.

What ``aggressive`` deliberately does **not** do
-----------------------------------------------
These are not omissions to be filled in later; they are refusals, and they are
the reason the profile can be enabled without turning this into an
access-control-defeating tool:

* **No CAPTCHA or challenge solving.** Defeating a bot challenge means defeating
  a control the publisher put there deliberately.
* **No headless browser driving a challenge to completion.** Same reason, with
  more infrastructure.
* **No proxy or IP rotation to get around a block.** A block by IP is a stated
  refusal; moving to another address hides it rather than answering it.
* **No user-agent cycling to impersonate a crowd.** One coherent identity, held
  for the whole run, is honest; a rotating pool is theatre that mostly gets
  rate-limited.

When the site still refuses after ``aggressive``, the run report says so and
names the routes that actually work: a Cloudflare Access service token if the
publisher issues one, an official API or bulk download, or an agreement with the
publisher. Those are the only honest ways past a deliberate block.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional

log = logging.getLogger(__name__)

POLITE = "polite"
STANDARD = "standard"
AGGRESSIVE = "aggressive"

PROFILES = (POLITE, STANDARD, AGGRESSIVE)
DEFAULT = POLITE

# A single, coherent Chrome identity. Deliberately not a list: rotating
# user-agents is the thing that makes a client look *less* like a browser, and it
# is the first signal a WAF scores.
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Fetching a PDF from a page: the Accept list a browser sends for a document
# navigation, plus the PDF types so a server that negotiates content returns the
# document rather than an HTML wrapper.
DOCUMENT_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "application/pdf;q=0.9,"
    "image/avif,image/webp,*/*;q=0.8"
)


def normalise(profile: Optional[str]) -> str:
    """A known profile name, falling back to the safe one.

    An unknown value is not an error: a site row written by an older version, or
    a typo in an API call, must not become a crawl that pretends to be more
    aggressive than the operator asked for.
    """
    value = (profile or "").strip().lower()
    if value in PROFILES:
        return value
    if value:
        log.info("unknown crawl profile %r; using %s", profile, DEFAULT)
    return DEFAULT


def is_aggressive(profile: Optional[str]) -> bool:
    return normalise(profile) == AGGRESSIVE


def _browser_headers(language: str) -> Dict[str, str]:
    """The header set a modern Chrome sends for a top-level navigation."""
    return {
        "User-Agent": BROWSER_UA,
        "Accept": DOCUMENT_ACCEPT,
        "Accept-Language": language,
        "Accept-Encoding": "gzip, deflate, br",
        "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        # The three that matter most: a Chrome UA without these is the signature
        # WAFs score first, because no browser omits them.
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }


@dataclass
class FetchPolicy:
    """Resolved fetch behaviour for one site, derived from its profile."""

    profile: str = DEFAULT
    language: str = "en-GB,en;q=0.9"
    timeout: float = 8.0
    workers: int = 4
    http2: bool = False
    persistent_client: bool = False
    retry_on_transient_block: bool = False
    mine_published_interfaces: bool = False
    impersonate_tls: bool = False
    notes: List[str] = field(default_factory=list)

    @property
    def aggressive(self) -> bool:
        return self.profile == AGGRESSIVE

    def headers(self, *, referer: Optional[str] = None, document: bool = False) -> Dict[str, str]:
        """Request headers for one fetch.

        ``polite`` keeps the identifying bot agent — the honest default for a
        site you have no agreement with. The higher profiles claim to be a
        browser, and then behave like one consistently: same identity for the
        whole run, referer from the page that linked here.
        """
        if self.profile == POLITE:
            headers = {
                "User-Agent": (
                    "Metamorph-KB/1.0 (+knowledge base builder; "
                    "contact the deployment operator)"
                ),
                "Accept": DOCUMENT_ACCEPT if document else "text/html,application/xhtml+xml",
                "Accept-Language": self.language,
            }
            if referer:
                headers["Referer"] = referer
            return headers

        headers = _browser_headers(self.language)
        if document:
            headers["Accept"] = DOCUMENT_ACCEPT
        if referer:
            headers["Referer"] = referer
            # A same-origin referer means the navigation came from a link on the
            # site, which is what actually happened.
            headers["Sec-Fetch-Site"] = "same-origin"
        else:
            # A direct top-level navigation has no referer and says so.
            headers["Sec-Fetch-Site"] = "none"
        return headers

    def describe(self) -> Dict[str, object]:
        return {
            "profile": self.profile,
            "timeout": self.timeout,
            "workers": self.workers,
            "http2": self.http2,
            "persistent_client": self.persistent_client,
            "retry_on_transient_block": self.retry_on_transient_block,
            "mine_published_interfaces": self.mine_published_interfaces,
            "impersonate_tls": self.impersonate_tls,
            "notes": list(self.notes),
        }


def for_profile(
    profile: Optional[str],
    *,
    base_timeout: float,
    base_workers: int,
) -> FetchPolicy:
    """Build the policy for a site, keeping the deployment's own limits.

    The deployment's timeout and worker count stay the floor: a profile may ask
    for more patience, never for a request rate the operator did not allow.
    """
    resolved = normalise(profile)
    if resolved == POLITE:
        return FetchPolicy(
            profile=POLITE,
            timeout=base_timeout,
            workers=base_workers,
            notes=["identifies itself; no browser headers"],
        )
    if resolved == STANDARD:
        return FetchPolicy(
            profile=STANDARD,
            timeout=base_timeout,
            workers=base_workers,
            http2=True,
            persistent_client=True,
            notes=["coherent browser headers; session cookies kept within a run"],
        )
    return FetchPolicy(
        profile=AGGRESSIVE,
        timeout=max(base_timeout, float(os.getenv("KB_AGGRESSIVE_TIMEOUT", "20"))),
        workers=max(base_workers, int(os.getenv("KB_AGGRESSIVE_WORKERS", "6"))),
        http2=True,
        persistent_client=True,
        retry_on_transient_block=True,
        mine_published_interfaces=True,
        impersonate_tls=_curl_cffi_available(),
        notes=[
            "coherent browser headers",
            "session cookies and HTTP/2 for the whole run",
            "referer chain from the linking page",
            "retries a transient 403 once with a fresh session",
            "mines feeds, sitemaps and JSON-LD before crawling",
        ]
        + (
            ["TLS fingerprint impersonation (curl_cffi installed)"]
            if _curl_cffi_available()
            else ["TLS impersonation unavailable: install curl_cffi to enable"]
        ),
    )


def _curl_cffi_available() -> bool:
    """Whether optional TLS impersonation is possible in this image.

    Optional on purpose: it is a nice-to-have that makes the handshake match the
    headers we already send, and it must not become a hard dependency of the
    crawl. A deployment without it is slower against some WAFs, not broken.
    """
    try:
        import curl_cffi  # noqa: F401

        return True
    except Exception:  # noqa: BLE001 - absence is the expected case
        return False


# ----------------------------------------------------------------------
# Published interfaces
# ----------------------------------------------------------------------
# Paths a content site conventionally publishes. Tried only for ``aggressive``,
# and only the ones that answer with a feed: a 404 costs nothing and is not an
# error worth reporting.
FEED_PATHS = (
    "/feed",
    "/feed/",
    "/rss",
    "/rss.xml",
    "/atom.xml",
    "/feed.xml",
    "/index.xml",
    "/feed/rss",
    "/news/feed",
    "/en/feed",
    "/blog/feed",
    "/?feed=rss2",
)

# Where a site usually exposes its machine-readable catalogue.
SITEMAP_HINTS = ("/sitemap.xml", "/sitemap_index.xml", "/sitemap-index.xml", "/wp-sitemap.xml")


def feed_paths() -> tuple:
    return FEED_PATHS


def sitemap_hints() -> tuple:
    return SITEMAP_HINTS
