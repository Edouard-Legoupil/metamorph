"""Reaching a document that a site does not serve plainly.

Two problems, one module, because they are the same problem in different clothes:
the URL you were given is not the thing you need to fetch.

**Cloudflare Access.** A protected site answers a bare request with a 302 to a
login, or a 403. Cloudflare Access issues *service tokens* — a client id and a
secret — that a client presents on **every** request as
``CF-Access-Client-Id`` and ``CF-Access-Client-Secret``. There is no token
exchange in that flow: the pair *is* the credential, and minting a bearer token
first is a separate, optional mechanism that needs the team's own Access domain.

This distinction matters because getting it wrong looks like an empty site
rather than a configuration error. Metamorph had two implementations: the
knowledge-base discovery path sent the service-token headers, and the legacy
website crawler sent only an OAuth2 bearer minted at a hardcoded global URL that
cannot be right for any specific deployment. Proposal-drafter (the sibling
project this was ported from) sends the service-token headers directly. There is
now one implementation — this module — and both crawlers call it, so the two
paths cannot drift again.

**PDF.js viewer URLs.** ``https://site/media/123/pdf.js/web/viewer.html?file=/a.pdf``
is a page that *displays* a PDF; fetching it returns an HTML shell with no
document text. Proposal-drafter resolves the ``file`` parameter to the real
document before downloading, which is why it can read UNHCR reports. The same
resolution happens here, and the caller fetches the document instead of the shell.

Nothing in this module performs I/O by itself: the caller supplies the HTTP
client for the optional token exchange, so the same code serves a ``requests``
session and an ``httpx`` client without importing either.
"""

from __future__ import annotations

import logging
import posixpath
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse, urlunparse

log = logging.getLogger(__name__)

SERVICE_TOKEN_ID_HEADER = "CF-Access-Client-Id"
SERVICE_TOKEN_SECRET_HEADER = "CF-Access-Client-Secret"

# What a viewer URL looks like. Checked against the lower-cased path.
_PDF_VIEWER_MARKERS = ("/pdf.js/", "/pdfjs/")
_PDF_VIEWER_PATHS = ("/viewer.html", "/viewer.htm")


# ----------------------------------------------------------------------
# Cloudflare Access
# ----------------------------------------------------------------------
def service_token_headers(client_id: Optional[str], client_secret: Optional[str]) -> Dict[str, str]:
    """The two headers a Cloudflare Access service token is presented as.

    Returns an empty mapping when either half is missing: half a service token is
    never sent, because a request carrying an id and no secret is a failed
    authentication rather than an unauthenticated one, and the site's answer
    would not say which.
    """
    if not client_id or not client_secret:
        return {}
    return {
        SERVICE_TOKEN_ID_HEADER: client_id,
        SERVICE_TOKEN_SECRET_HEADER: client_secret,
    }


def access_headers(
    client_id: Optional[str],
    client_secret: Optional[str],
    token_url: Optional[str] = None,
    *,
    post: Optional[Callable[..., Any]] = None,
    timeout: float = 10.0,
) -> Tuple[Dict[str, str], Optional[str]]:
    """Headers for a protected site, and a note saying what was used.

    The service token is the primary mechanism and needs no network call. A
    bearer token is minted **only** when the operator supplied a token URL — the
    endpoint belongs to their Access domain, so a default cannot be invented.
    Sending both when both are configured is harmless, and means one
    misconfigured mechanism does not make a site look empty.

    ``post`` is the caller's HTTP client (``requests.post``,
    ``net_guard.GuardedClient(...).post``, anything with that signature returning
    an object with ``status_code`` and ``json()``). Without it only the service
    token is produced.
    """
    headers = service_token_headers(client_id, client_secret)
    note = "service token" if headers else None

    if headers and token_url and post is not None:
        try:
            response = post(
                token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "audience": client_id,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            if getattr(response, "status_code", None) == 200:
                token = (response.json() or {}).get("access_token")
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                    note = "service token + bearer"
            else:
                log.info(
                    "Cloudflare token endpoint returned %s; using service token only",
                    getattr(response, "status_code", None),
                )
        except Exception as exc:  # noqa: BLE001 - the optional path must not break the crawl
            log.info("Cloudflare token request failed (%s); using service token only", exc)

    return headers, note


# ----------------------------------------------------------------------
# PDF.js viewer
# ----------------------------------------------------------------------
def _looks_like_pdf_viewer(path: str) -> bool:
    lower = (path or "").lower()
    if any(marker in lower for marker in _PDF_VIEWER_MARKERS):
        return True
    return lower.endswith(_PDF_VIEWER_PATHS)


def pdf_viewer_document_url(url: str) -> Optional[str]:
    """The document a PDF.js viewer page displays, or ``None``.

    ``None`` means "this is not a viewer URL" — the caller should fetch what it
    was given. The result is absolute, with the viewer's own query string
    dropped: keeping it would ask the PDF endpoint to interpret ``file=`` and
    ``page=`` parameters that belong to the shell.

    A relative ``file`` value resolves against the **viewer page's own
    directory**, which is exactly how a browser resolves it: PDF.js treats the
    parameter as a URL relative to the viewer document. (UNHCR passes absolute
    paths, so they take the branch above and never depend on this rule.)
    """
    if not url:
        return None
    parsed = urlparse(url)
    if not _looks_like_pdf_viewer(parsed.path or ""):
        return None

    file_param = (parse_qs(parsed.query or "").get("file") or [None])[0]
    if not file_param:
        return None

    target = file_param.strip()
    if target.lower().startswith(("http://", "https://")):
        return target
    if target.startswith("/"):
        return urlunparse((parsed.scheme, parsed.netloc, posixpath.normpath(target), "", "", ""))

    base_dir = posixpath.dirname(parsed.path or "")
    joined = posixpath.normpath(posixpath.join(base_dir, target))
    return urlunparse((parsed.scheme, parsed.netloc, joined, "", "", ""))


# ----------------------------------------------------------------------
# Where the credential comes from
# ----------------------------------------------------------------------
SITE = "site"
DEPLOYMENT = "deployment"


def resolve_credentials(
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    token_url: Optional[str] = None,
) -> Dict[str, Optional[str]]:
    """The credential to use for a fetch: the site's, else the deployment's.

    Proposal-drafter configures Cloudflare once for the whole process, in the
    environment, and every fetch picks it up. Metamorph required the credential
    on each reference site or website row and never consulted the deployment
    setting — so a deployment configured exactly as proposal-drafter expects
    still crawled as an anonymous client, and the failure looked like a site with
    nothing on it.

    A site-level value wins, including a *half* value: if a curator typed only a
    client id, that is a mistake worth surfacing rather than silently completing
    from the environment with a secret that belongs to a different token.

    ``source`` is returned so a run report and a screen can say *which*
    credential was used — "configured" is ambiguous when the answer is "by the
    deployment, for every site".
    """
    site_id = (client_id or "").strip()
    site_secret = (client_secret or "").strip()
    site_url = (token_url or "").strip()

    if site_id or site_secret:
        return {
            "client_id": site_id or None,
            "client_secret": site_secret or None,
            "token_url": site_url or None,
            "source": SITE,
        }

    from app.core.config import settings

    deployment_id = (getattr(settings, "cf_access_client_id", "") or "").strip()
    deployment_secret = (getattr(settings, "cf_access_client_secret", "") or "").strip()
    deployment_url = (getattr(settings, "cf_token_url", "") or "").strip()
    if deployment_id or deployment_secret:
        return {
            "client_id": deployment_id or None,
            "client_secret": deployment_secret or None,
            "token_url": deployment_url or None,
            "source": DEPLOYMENT,
        }

    return {"client_id": None, "client_secret": None, "token_url": site_url or None, "source": None}


# ----------------------------------------------------------------------
# What kind of block is this?
# ----------------------------------------------------------------------
CHALLENGE = "challenge"
ACCESS = "access"
THROTTLED = "throttled"

_BLOCK_STATUSES = (401, 403, 429, 503)


def classify_block(status_code: int, headers: Any, body: str = "") -> Optional[Dict[str, str]]:
    """Why a response arrived instead of the document, when it did.

    The distinction is the operator's whole next move, and the two are easy to
    confuse because both are Cloudflare and both are a 403:

    * **challenge** — bot management (``cf-mitigated: challenge``). A service
      token does not satisfy it: the site wants a browser to solve a challenge.
      Measured 2026-12-10 on ``www.unhcr.org/evaluation``, which answers
      ``403`` with exactly that header. Telling an operator to "configure Access
      credentials" here sends them to fix the wrong thing.
    * **access** — an Access policy (``cf-mitigated: login``, a redirect to a
      login domain, or a bare 401/403 from a Cloudflare-fronted host). A service
      token is precisely the remedy.

    ``headers`` may be a ``requests`` or ``httpx`` header mapping; only ``get`` is
    used, so neither library is imported.
    """
    if status_code not in _BLOCK_STATUSES:
        return None

    def header(name: str) -> str:
        try:
            return str(headers.get(name) or "").lower()
        except Exception:  # noqa: BLE001 - a missing mapping is not a failure
            return ""

    mitigated = header("cf-mitigated")
    if status_code in (429, 503) and not mitigated:
        return {
            "kind": THROTTLED,
            "reason": f"HTTP {status_code} from a rate-limiting or unavailable edge",
            "remedy": "Slow the crawl or retry later; this is not a credential problem.",
        }
    if mitigated in ("challenge", "block"):
        return {
            "kind": CHALLENGE,
            "reason": f"HTTP {status_code}: Cloudflare bot challenge (cf-mitigated: {mitigated or 'block'})",
            "remedy": (
                "A bot challenge is solved by a browser, not by a credential. Use a "
                "source that serves the document directly, or arrange an allowlisted "
                "route with the publisher."
            ),
        }
    if mitigated == "login" or "cloudflareaccess" in body.lower():
        return {
            "kind": ACCESS,
            "reason": f"HTTP {status_code}: Cloudflare Access login required",
            "remedy": "Configure the site's Cloudflare Access service token.",
        }
    if status_code in (401, 403):
        return {
            "kind": ACCESS,
            "reason": f"HTTP {status_code}: the site refused an unauthenticated request",
            "remedy": (
                "If the site uses Cloudflare Access, configure its service token; "
                "otherwise check that the URL is public."
            ),
        }
    return {
        "kind": THROTTLED,
        "reason": f"HTTP {status_code}",
        "remedy": "Retry later.",
    }


def resolve_document_url(url: str) -> str:
    """``url``, or the document it displays when it is a viewer page."""
    return pdf_viewer_document_url(url) or url
