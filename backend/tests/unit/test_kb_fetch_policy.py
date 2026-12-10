"""The crawl posture: what each profile may do, and what none of them does.

Two things need pinning. First, that a profile cannot silently exceed what the
operator asked for — an unknown value, or a deployment limit, must not become a
harder crawl. Second, that the refusals stay refusals: there is no code path that
solves a challenge, rotates proxies, or cycles user agents, and these tests make
adding one a deliberate, visible act rather than a quiet import.
"""

from __future__ import annotations

import pathlib

import pytest

from app.services.kb import fetch_policy


def test_an_unknown_profile_falls_back_to_polite():
    """A typo must not crawl a site harder than the operator chose."""
    assert fetch_policy.normalise("agressive") == fetch_policy.POLITE  # sic: one g
    assert fetch_policy.normalise("") == fetch_policy.POLITE
    assert fetch_policy.normalise(None) == fetch_policy.POLITE
    assert fetch_policy.normalise("AGGRESSIVE") == fetch_policy.AGGRESSIVE


def test_polite_identifies_itself_and_claims_no_browser_headers():
    policy = fetch_policy.for_profile("polite", base_timeout=8, base_workers=4)
    headers = policy.headers()
    assert "Metamorph" in headers["User-Agent"]
    assert "sec-ch-ua" not in headers
    assert "Sec-Fetch-Mode" not in headers
    assert policy.http2 is False
    assert policy.mine_published_interfaces is False


def test_standard_presents_a_coherent_browser_request():
    policy = fetch_policy.for_profile("standard", base_timeout=8, base_workers=4)
    headers = policy.headers()
    assert "Chrome" in headers["User-Agent"]
    # The three headers whose absence is the first thing a WAF scores.
    assert headers["sec-ch-ua"]
    assert headers["Sec-Fetch-Mode"] == "navigate"
    assert headers["Sec-Fetch-Dest"] == "document"
    assert policy.persistent_client is True


def test_aggressive_adds_the_published_interfaces_and_a_referer():
    policy = fetch_policy.for_profile("aggressive", base_timeout=8, base_workers=4)
    assert policy.mine_published_interfaces is True
    assert policy.retry_on_transient_block is True
    assert policy.http2 is True

    headers = policy.headers(referer="https://site.example/index")
    assert headers["Referer"] == "https://site.example/index"
    assert headers["Sec-Fetch-Site"] == "same-origin"

    direct = policy.headers()
    assert "Referer" not in direct
    # A direct navigation has no referer and says so, rather than pretending to
    # be same-origin — a contradiction a WAF scores.
    assert direct["Sec-Fetch-Site"] == "none"


def test_no_profile_asks_for_more_concurrency_than_the_deployment_allows():
    """The deployment's limits are a floor the profile raises, never lowers."""
    for name in fetch_policy.PROFILES:
        policy = fetch_policy.for_profile(name, base_timeout=30, base_workers=12)
        assert policy.timeout >= 30
        assert policy.workers >= 12


def test_every_profile_can_be_asked_for_a_document():
    for name in fetch_policy.PROFILES:
        headers = fetch_policy.for_profile(name, base_timeout=8, base_workers=4).headers(
            document=True
        )
        assert "application/pdf" in headers["Accept"]


# ----------------------------------------------------------------------
# The refusals
# ----------------------------------------------------------------------
def test_the_module_contains_no_challenge_solving_or_evasion():
    """A social guard, made mechanical.

    These strings must not appear anywhere in the fetch-policy or discovery
    implementation. If a future change adds CAPTCHA solving, proxy rotation or
    user-agent cycling, this test fails and the change has to be argued for.
    """
    forbidden = (
        "2captcha",
        "anti-captcha",
        "anticaptcha",
        "capsolver",
        "deathbycaptcha",
        "solve_captcha",
        "captcha_solver",
        "proxy_rotat",
        "rotate_proxy",
        "proxy_list",
        "user_agents =",
        "random.choice(agents",
        "undetected",
        "cloudscraper",
    )
    # <pkg>/tests/unit/test_x.py -> <pkg>, in the image and in a checkout alike.
    services = pathlib.Path(__file__).resolve().parents[2] / "app" / "services"
    targets = (
        services / "kb" / "fetch_policy.py",
        services / "kb" / "discovery.py",
        services / "document_access.py",
    )
    haystack = "\n".join(t.read_text(encoding="utf-8").lower() for t in targets)
    for needle in forbidden:
        assert needle not in haystack, (
            f"{needle!r} appears in the crawl implementation: challenge solving or "
            "block evasion is a deliberate non-goal (see fetch_policy docstring)"
        )


def test_the_policy_documents_its_own_limit():
    """The refusal must be stated where an operator reading the code will see it."""
    doc = fetch_policy.__doc__ or ""
    lowered = doc.lower()
    for phrase in ("no captcha", "no proxy", "no user-agent cycling"):
        assert phrase in lowered


# ----------------------------------------------------------------------
# Published interfaces
# ----------------------------------------------------------------------
def test_an_rss_feed_yields_its_item_links():
    xml = """<?xml version="1.0"?>
    <rss version="2.0"><channel>
      <item><title>A</title><link>https://site.example/a.pdf</link></item>
      <item><title>B</title><link>/b</link></item>
    </channel></rss>"""
    from app.services.kb import discovery

    links = discovery.parse_feed(xml, "https://site.example/feed")
    assert "https://site.example/a.pdf" in links
    assert "https://site.example/b" in links


def test_an_atom_feed_yields_its_entry_links():
    xml = """<?xml version="1.0"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry><link href="https://site.example/report.pdf"/></entry>
    </feed>"""
    from app.services.kb import discovery

    assert discovery.parse_feed(xml, "https://site.example/atom.xml") == [
        "https://site.example/report.pdf"
    ]


def test_a_guid_is_used_when_an_item_has_no_link():
    xml = "<rss><item><guid>https://site.example/x.pdf</guid></item></rss>"
    from app.services.kb import discovery

    assert discovery.parse_feed(xml, "https://site.example/feed") == [
        "https://site.example/x.pdf"
    ]


def test_a_malformed_feed_yields_nothing_rather_than_raising():
    from app.services.kb import discovery

    assert discovery.parse_feed("<rss><item><link>", "https://s.example/f") == []


def test_jsonld_content_url_is_read_as_a_document():
    html = """<html><head>
    <script type="application/ld+json">
    {"@type":"Dataset","name":"x","distribution":[{"@type":"DataDownload",
      "contentUrl":"https://site.example/data/report.pdf"}]}
    </script></head></html>"""
    from app.services.kb import discovery

    assert discovery.jsonld_document_urls(html, "https://site.example/p") == [
        "https://site.example/data/report.pdf"
    ]


def test_jsonld_graph_is_walked():
    html = """<script type="application/ld+json">
    {"@graph":[{"@type":"Publication","contentUrl":"/files/a.pdf"}]}
    </script>"""
    from app.services.kb import discovery

    assert discovery.jsonld_document_urls(html, "https://site.example/x") == [
        "https://site.example/files/a.pdf"
    ]


def test_a_non_document_jsonld_url_is_ignored():
    """`url` is often the page itself; only document URLs are collected."""
    html = """<script type="application/ld+json">
    {"@type":"WebPage","url":"https://site.example/about"}
    </script>"""
    from app.services.kb import discovery

    assert discovery.jsonld_document_urls(html, "https://site.example/x") == []


def test_broken_jsonld_is_skipped():
    html = '<script type="application/ld+json">{not json</script>'
    from app.services.kb import discovery

    assert discovery.jsonld_document_urls(html, "https://site.example/x") == []


@pytest.mark.parametrize("name", fetch_policy.PROFILES)
def test_a_profile_describes_itself_for_the_run_report(name):
    described = fetch_policy.for_profile(name, base_timeout=8, base_workers=4).describe()
    assert described["profile"] == name
    assert isinstance(described["notes"], list) and described["notes"]
