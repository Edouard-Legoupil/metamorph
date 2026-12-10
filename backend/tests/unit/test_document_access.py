"""One mechanism for reaching a document a site does not serve plainly.

Two things are pinned here. First, the Cloudflare Access credential is a service
token presented as two headers — not a bearer minted from a global URL, which is
what made a working credential look broken. Second, a PDF.js viewer URL is a
shell and must resolve to the document it displays; otherwise a crawl collects
the viewer's toolbar and reports a document with no text.

The same module serves the knowledge-base discovery path and the legacy website
crawler, so these assertions protect both.
"""

from __future__ import annotations

import json

import pytest

from app.services import document_access as da


# ----------------------------------------------------------------------
# Cloudflare Access
# ----------------------------------------------------------------------
def test_a_complete_service_token_becomes_two_headers():
    headers = da.service_token_headers("id", "secret")
    assert headers == {
        "CF-Access-Client-Id": "id",
        "CF-Access-Client-Secret": "secret",
    }


def test_half_a_service_token_is_never_sent():
    """An id without a secret is a failed authentication, not an
    unauthenticated request — and the site's answer does not say which."""
    assert da.service_token_headers("id", "") == {}
    assert da.service_token_headers("", "secret") == {}
    assert da.service_token_headers(None, None) == {}


def test_no_network_call_happens_without_a_token_url():
    called = []

    def post(*args, **kwargs):  # pragma: no cover - asserted not to run
        called.append(args)

    headers, note = da.access_headers("id", "secret", None, post=post)
    assert headers["CF-Access-Client-Id"] == "id"
    assert note == "service token"
    assert called == []


class _Response:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


def test_a_configured_token_url_produces_a_bearer_as_well():
    seen = {}

    def post(url, data=None, headers=None):
        seen["url"] = url
        seen["data"] = data
        return _Response(payload={"access_token": "abc", "expires_in": 3600})

    headers, note = da.access_headers(
        "id", "secret", "https://team.cloudflareaccess.com/cdn-cgi/access/token", post=post
    )
    assert seen["url"].endswith("/cdn-cgi/access/token")
    assert seen["data"]["grant_type"] == "client_credentials"
    assert headers["Authorization"] == "Bearer abc"
    assert headers["CF-Access-Client-Id"] == "id"
    assert note == "service token + bearer"


def test_a_failed_exchange_degrades_to_the_service_token():
    def post(url, data=None, headers=None):
        return _Response(status_code=403)

    headers, note = da.access_headers("id", "secret", "https://x/token", post=post)
    assert "Authorization" not in headers
    assert headers["CF-Access-Client-Id"] == "id"
    assert note == "service token"


def test_an_exchange_that_raises_does_not_break_the_crawl():
    def post(url, data=None, headers=None):
        raise RuntimeError("network down")

    headers, _note = da.access_headers("id", "secret", "https://x/token", post=post)
    assert headers["CF-Access-Client-Secret"] == "secret"


def test_no_credential_produces_no_headers():
    headers, note = da.access_headers("", "", None)
    assert headers == {}
    assert note is None


# ----------------------------------------------------------------------
# PDF.js viewer
# ----------------------------------------------------------------------
def test_unhcr_viewer_resolves_to_an_absolute_pdf_path():
    url = (
        "https://www.unhcr.org/media/12345/pdf.js/web/viewer.html"
        "?file=/sites/default/files/2024-05/report.pdf&page=2"
    )
    assert (
        da.pdf_viewer_document_url(url)
        == "https://www.unhcr.org/sites/default/files/2024-05/report.pdf"
    )


def test_a_relative_file_resolves_against_the_viewer_page_directory():
    """PDF.js resolves `file` as a URL relative to the viewer document, so a
    versioned bundle keeps its own directory."""
    url = "https://example.org/web/pdf.js/2.16/web/viewer.html?file=annual.pdf"
    assert da.pdf_viewer_document_url(url) == "https://example.org/web/pdf.js/2.16/web/annual.pdf"


def test_the_stock_viewer_resolves_into_its_own_directory():
    url = "https://example.org/web/viewer.html?file=docs/annual.pdf"
    assert da.pdf_viewer_document_url(url) == "https://example.org/web/docs/annual.pdf"


def test_a_relative_path_escaping_upwards_is_normalised():
    url = "https://example.org/a/b/viewer.html?file=../docs/annual.pdf"
    assert da.pdf_viewer_document_url(url) == "https://example.org/a/docs/annual.pdf"


def test_a_percent_encoded_file_parameter_is_decoded():
    url = "https://example.org/pdf.js/web/viewer.html?file=%2Ffiles%2Fannual%20report.pdf"
    assert (
        da.pdf_viewer_document_url(url)
        == "https://example.org/files/annual report.pdf"
    )


def test_an_absolute_file_url_is_returned_as_is():
    url = "https://example.org/viewer.html?file=https://cdn.example.net/report.pdf"
    assert da.pdf_viewer_document_url(url) == "https://cdn.example.net/report.pdf"


def test_a_viewer_without_a_file_parameter_is_not_resolved():
    """Nothing to resolve to: fetching the page is the only honest option."""
    assert da.pdf_viewer_document_url("https://example.org/viewer.html") is None


def test_a_download_endpoint_with_file_is_not_a_viewer():
    assert da.pdf_viewer_document_url("https://example.org/download?file=report.pdf") is None


def test_a_plain_document_is_not_touched():
    url = "https://example.org/reports/2024.pdf"
    assert da.pdf_viewer_document_url(url) is None
    assert da.resolve_document_url(url) == url


def test_resolve_returns_the_input_when_there_is_nothing_to_unwrap():
    assert da.resolve_document_url("") == ""
    assert da.resolve_document_url("https://example.org/a.html") == "https://example.org/a.html"


# ----------------------------------------------------------------------
# Where the credential comes from
# ----------------------------------------------------------------------
@pytest.fixture()
def no_deployment_credential(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "cf_access_client_id", "")
    monkeypatch.setattr(settings, "cf_access_client_secret", "")
    monkeypatch.setattr(settings, "cf_token_url", "")
    return settings


def test_a_site_credential_is_used_as_given(no_deployment_credential):
    resolved = da.resolve_credentials("site-id", "site-secret", "https://team/cdn-cgi/access/token")
    assert resolved == {
        "client_id": "site-id",
        "client_secret": "site-secret",
        "token_url": "https://team/cdn-cgi/access/token",
        "source": da.SITE,
    }


def test_a_bare_site_row_falls_back_to_the_deployment_credential(monkeypatch, no_deployment_credential):
    """Proposal-drafter configures Cloudflare once in the environment. Metamorph
    required it per site and never looked at the deployment setting, so that
    configuration did nothing."""
    monkeypatch.setattr(no_deployment_credential, "cf_access_client_id", "deploy-id")
    monkeypatch.setattr(no_deployment_credential, "cf_access_client_secret", "deploy-secret")

    resolved = da.resolve_credentials(None, None, None)
    assert resolved["client_id"] == "deploy-id"
    assert resolved["client_secret"] == "deploy-secret"
    assert resolved["source"] == da.DEPLOYMENT


def test_half_a_site_credential_wins_and_is_not_completed_from_the_environment(
    monkeypatch, no_deployment_credential
):
    """A site with an id and no secret is a mistake. Completing it from the
    environment would pair an id with a secret that belongs to a different
    token, and the failure would look like a bad credential rather than a typo."""
    monkeypatch.setattr(no_deployment_credential, "cf_access_client_id", "deploy-id")
    monkeypatch.setattr(no_deployment_credential, "cf_access_client_secret", "deploy-secret")

    resolved = da.resolve_credentials("site-id", "", None)
    assert resolved["client_id"] == "site-id"
    assert resolved["client_secret"] is None
    assert resolved["source"] == da.SITE
    assert da.service_token_headers(resolved["client_id"], resolved["client_secret"]) == {}


def test_no_credential_anywhere_reports_none(no_deployment_credential):
    resolved = da.resolve_credentials(None, None, None)
    assert resolved["client_id"] is None
    assert resolved["source"] is None


def test_whitespace_is_not_a_credential(no_deployment_credential):
    resolved = da.resolve_credentials("   ", "  ", None)
    assert resolved["client_id"] is None
    assert resolved["source"] is None


# ----------------------------------------------------------------------
# What kind of block is this?
# ----------------------------------------------------------------------
def test_a_bot_challenge_is_not_solved_by_a_service_token():
    """Measured on www.unhcr.org/evaluation on 2026-12-10: 403 with
    `cf-mitigated: challenge`. A service token does not satisfy that, so the
    remedy must not tell an operator to configure one."""
    block = da.classify_block(
        403,
        {"server": "cloudflare", "cf-mitigated": "challenge", "cf-ray": "a67c2cd248cc22c3-CDG"},
    )
    assert block["kind"] == da.CHALLENGE
    assert "challenge" in block["reason"].lower()
    assert "service token" not in block["remedy"].lower()
    assert "browser" in block["remedy"].lower()


def test_an_access_policy_is_solved_by_a_service_token():
    block = da.classify_block(403, {"cf-mitigated": "login", "server": "cloudflare"})
    assert block["kind"] == da.ACCESS
    assert "service token" in block["remedy"].lower()


def test_a_plain_403_from_a_cloudflare_host_reads_as_access_but_stays_honest():
    block = da.classify_block(401, {"server": "cloudflare", "cf-ray": "1"})
    assert block["kind"] == da.ACCESS
    assert "if the site uses cloudflare access" in block["remedy"].lower()


def test_a_rate_limit_is_its_own_kind():
    block = da.classify_block(429, {})
    assert block["kind"] == da.THROTTLED
    assert "credential" in block["remedy"].lower()


def test_a_normal_response_is_not_a_block():
    assert da.classify_block(200, {"server": "cloudflare"}) is None
    assert da.classify_block(404, {}) is None


def test_headers_of_any_mapping_type_are_accepted():
    """The classifier serves a requests session and an httpx client, so it must
    not assume either header object."""

    class Headers:
        def get(self, name):
            return {"cf-mitigated": "challenge"}.get(name)

    assert da.classify_block(403, Headers())["kind"] == da.CHALLENGE
    assert da.classify_block(403, {})["kind"] == da.ACCESS
