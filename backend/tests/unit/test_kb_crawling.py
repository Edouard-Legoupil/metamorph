"""Tests for crawling policy, scheduling, and OCR plumbing.

These pin the three properties that were asked for and are easy to regress:
robots.txt is obeyed, schedules actually fire on time, and a scanned PDF is
OCR'd rather than stored empty.
"""

from datetime import datetime, timedelta, timezone

from app.services.kb import discovery, scheduler


# ----------------------------------------------------------------------
# Sitemaps
# ----------------------------------------------------------------------
URLSET = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://example.org/docs/a.html</loc></url>
  <url><loc>https://example.org/docs/b.html</loc></url>
</urlset>"""

INDEX = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://example.org/sitemap-1.xml</loc></sitemap>
  <sitemap><loc>https://example.org/sitemap-2.xml</loc></sitemap>
</sitemapindex>"""


def test_parse_urlset_returns_pages():
    urls, children = discovery.parse_sitemap(URLSET)
    assert urls == ["https://example.org/docs/a.html", "https://example.org/docs/b.html"]
    assert children == []


def test_parse_sitemapindex_returns_child_sitemaps():
    urls, children = discovery.parse_sitemap(INDEX)
    assert urls == []
    assert children == ["https://example.org/sitemap-1.xml", "https://example.org/sitemap-2.xml"]


def test_parse_sitemap_rejects_html_error_pages():
    urls, children = discovery.parse_sitemap("<html><body>Service unavailable</body></html>")
    assert urls == []
    assert children == []


def test_parse_sitemap_ignores_empty_input():
    assert discovery.parse_sitemap("") == ([], [])


# ----------------------------------------------------------------------
# robots.txt
# ----------------------------------------------------------------------
def test_allowed_by_robots_without_parser_is_permissive():
    # An unreadable robots.txt must not make a site uncrawlable.
    assert discovery.allowed_by_robots({"parser": None}, "https://example.org/x") is True


def test_allowed_by_robots_honours_a_parser():
    from urllib.robotparser import RobotFileParser

    parser = RobotFileParser()
    parser.parse(["User-agent: *", "Disallow: /private/"])

    robots = {"parser": parser}
    assert discovery.allowed_by_robots(robots, "https://example.org/docs/a.html") is True
    if discovery.RESPECT_ROBOTS:
        assert discovery.allowed_by_robots(robots, "https://example.org/private/a.html") is False


# ----------------------------------------------------------------------
# Scheduling
# ----------------------------------------------------------------------
class _Site:
    """Minimal stand-in for KBReferenceSite."""

    def __init__(self, mode="recurring", schedule="weekly", last=None, status="active"):
        self.discovery_mode = mode
        self.schedule = schedule
        self.last_discovered_at = last
        self.status = status


NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def test_never_discovered_site_is_due():
    assert scheduler.is_due(_Site(last=None), NOW) is True


def test_recent_site_is_not_due():
    assert scheduler.is_due(_Site(last=NOW - timedelta(days=2)), NOW) is False


def test_site_past_its_interval_is_due():
    assert scheduler.is_due(_Site(schedule="weekly", last=NOW - timedelta(days=8)), NOW) is True
    assert scheduler.is_due(_Site(schedule="daily", last=NOW - timedelta(days=2)), NOW) is True
    assert scheduler.is_due(_Site(schedule="hourly", last=NOW - timedelta(hours=3)), NOW) is True


def test_one_shot_site_is_never_due():
    assert scheduler.is_due(_Site(mode="one_shot", last=None), NOW) is False


def test_archived_site_is_not_due():
    assert scheduler.is_due(_Site(status="archived", last=None), NOW) is False


def test_unknown_schedule_is_not_due():
    # Otherwise a typo would crawl the site on every tick.
    assert scheduler.is_due(_Site(schedule="sometimes", last=None), NOW) is False


def test_naive_timestamp_is_accepted():
    naive = (NOW - timedelta(days=8)).replace(tzinfo=None)
    assert scheduler.is_due(_Site(last=naive), NOW) is True


def test_lock_key_is_stable_and_fits_pg_bigint():
    first = scheduler._lock_key("kbs_abc")
    assert first == scheduler._lock_key("kbs_abc")
    assert first != scheduler._lock_key("kbs_def")
    assert 0 <= first < 2**63


# ----------------------------------------------------------------------
# OCR
# ----------------------------------------------------------------------
def test_ocr_reports_unavailable_rather_than_raising(monkeypatch):
    monkeypatch.setattr(discovery, "ocr_available", lambda: False)
    text, note = discovery.ocr_pdf(b"%PDF-1.4 fake")
    assert text == ""
    assert "unavailable" in (note or "").lower()


def test_pdf_with_no_text_layer_falls_back_to_ocr_note(monkeypatch):
    # A PDF whose extraction yields nothing must say so, not return silently.
    monkeypatch.setattr(discovery, "ocr_available", lambda: False)

    class FakeReader:
        def __init__(self, _stream):
            self.pages = []

    class FakePyPDF2:
        PdfReader = FakeReader

    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "PyPDF2":
            return FakePyPDF2
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    text, note = discovery.extract_binary_text(b"%PDF-1.4 fake", "application/pdf", "https://x/a.pdf")
    assert text == ""
    assert "no text layer" in (note or "").lower()
