"""Tests for candidate discovery and evidence assignment.

Both are pure enough to test without a network or a database, and both had
failures worth pinning: discovery used to hash the *link text*, and evidence
selection used to give the same fact to every section.
"""

from app.services.kb import discovery
from app.services.kb import narrative


# ----------------------------------------------------------------------
# Discovery: link scoping
# ----------------------------------------------------------------------
HTML = """
<html><body>
  <a href="/reports/a.html">A</a>
  <a href="/reports/a.html#section">A again</a>
  <a href="https://other.example/x">External</a>
  <a href="mailto:x@example.org">Mail</a>
  <a href="/img/logo.png">Logo</a>
  <a href="/login">Sign in</a>
</body></html>
"""


def test_links_are_deduplicated_and_fragment_stripped():
    links = discovery.extract_links(HTML, "https://site.example/index", "https://site.example/", [])
    assert links == ["https://site.example/reports/a.html"]


def test_links_reject_external_binary_and_login():
    links = discovery.extract_links(HTML, "https://site.example/index", "https://site.example/", [])
    assert not any("other.example" in link for link in links)
    assert not any(link.endswith(".png") for link in links)
    assert not any(link.endswith("/login") for link in links)


def test_links_respect_scope_patterns():
    links = discovery.extract_links(HTML, "https://site.example/index", "https://site.example/", ["*/reports/*"])
    assert links == ["https://site.example/reports/a.html"]

    blocked = discovery.extract_links(HTML, "https://site.example/index", "https://site.example/", ["*/evaluation/*"])
    assert blocked == []


# ----------------------------------------------------------------------
# Discovery: metadata
# ----------------------------------------------------------------------
def _response(html: str, url: str = "https://site.example/report"):
    import httpx

    return httpx.Response(
        200,
        text=html,
        headers={"content-type": "text/html; charset=utf-8"},
        request=httpx.Request("GET", url),
    )


def test_metadata_extracts_title_description_and_date():
    html = """
    <html lang="en"><head>
      <title>Fallback title</title>
      <meta property="og:title" content="Kenya WASH Evaluation 2024">
      <meta name="description" content="Sanitation coverage rose from 62% to 78%.">
      <meta property="article:published_time" content="2024-11-30T09:00:00Z">
    </head><body><article><p>Body text about Kakuma.</p></article></body></html>
    """
    meta = discovery.extract_metadata(_response(html), "https://site.example/report")

    assert meta["title"] == "Kenya WASH Evaluation 2024"
    assert meta["description"] == "Sanitation coverage rose from 62% to 78%."
    assert meta["publication_date"] == "2024-11-30"
    assert meta["language"] == "en"
    assert "Body text about Kakuma." in meta["content_text"]


def test_metadata_drops_chrome_from_the_body():
    html = """
    <html><body>
      <nav>Home About Contact</nav>
      <article><p>Only this sentence matters.</p></article>
      <footer>Copyright notice</footer>
    </body></html>
    """
    meta = discovery.extract_metadata(_response(html), "https://site.example/report")
    assert "Only this sentence matters." in meta["content_text"]
    assert "Copyright notice" not in meta["content_text"]
    assert "Home About Contact" not in meta["content_text"]


def test_a_sign_in_page_is_recognised():
    html = "<html><head><title>Sign in</title></head><body>Please log in</body></html>"
    response = _response(html)
    meta = discovery.extract_metadata(response, "https://site.example/report")
    assert discovery.looks_like_login(response, meta)


def test_csv_is_read_as_text():
    import httpx

    response = httpx.Response(
        200,
        content=b"settlement,population\nKakuma,310000\n",
        headers={"content-type": "text/csv"},
        request=httpx.Request("GET", "https://site.example/pop.csv"),
    )
    meta = discovery.extract_metadata(response, "https://site.example/pop.csv")
    # A CSV is a table, and stays one. It used to fall through to the plain-text
    # branch and arrive as "settlement,population\nKakuma,310000", which is
    # neither readable nor parseable downstream.
    body = meta["content_text"]
    assert "| settlement | population |" in body, body
    assert "| Kakuma | 310000 |" in body, body
    assert "Kakuma,310000" not in body


# ----------------------------------------------------------------------
# Discovery: Cloudflare credentials
# ----------------------------------------------------------------------
def test_cloudflare_headers_only_when_configured():
    headers, note = discovery.cloudflare_headers("id", "secret", None)
    assert headers["CF-Access-Client-Id"] == "id"
    assert headers["CF-Access-Client-Secret"] == "secret"
    assert note == "service token"

    empty, _ = discovery.cloudflare_headers(None, None, None)
    assert empty == {}


def test_both_crawlers_send_the_same_cloudflare_credential():
    """One mechanism, two callers: the legacy website crawler must present the
    service token exactly as the knowledge-base discovery path does."""
    from app.services.website_crawler.crawler import CloudflareConfig, WebsiteCrawler

    discovery_headers, _note = discovery.cloudflare_headers("id", "secret", None)
    crawler = WebsiteCrawler(
        base_url="https://example.org",
        cloudflare=CloudflareConfig(
            enabled=True, cf_access_client_id="id", cf_access_client_secret="secret"
        ),
    )
    assert crawler._cloudflare_request_headers() == discovery_headers


# ----------------------------------------------------------------------
# PDF.js viewer pages
# ----------------------------------------------------------------------
def test_a_pdfjs_viewer_link_is_collected_as_its_document():
    """www.unhcr.org serves reports through a viewer page. Collecting the viewer
    gives the crawler an HTML shell with no report text in it."""
    from app.services.kb import discovery as disc

    html = (
        '<html><body><a href="https://www.unhcr.org/media/1/pdf.js/web/viewer.html'
        '?file=/sites/default/files/2024-05/report.pdf">Report</a></body></html>'
    )
    documents, pages, _ = discovery.extract_targets(
        html,
        "https://www.unhcr.org/evaluation",
        "https://www.unhcr.org/evaluation",
        [],
    )
    assert documents == ["https://www.unhcr.org/sites/default/files/2024-05/report.pdf"]
    assert pages == []


def test_a_viewer_link_is_deduplicated_against_the_document_it_shows():
    """The same report linked through the viewer and directly is one document."""
    from app.services.kb import discovery as disc

    html = (
        '<html><body>'
        '<a href="https://www.unhcr.org/media/1/pdf.js/web/viewer.html?file=/a.pdf">viewer</a>'
        '<a href="https://www.unhcr.org/a.pdf">direct</a>'
        '</body></html>'
    )
    documents, _pages, _ = discovery.extract_targets(
        html, "https://www.unhcr.org/x", "https://www.unhcr.org/x", []
    )
    assert documents == ["https://www.unhcr.org/a.pdf"]


def test_a_download_endpoint_is_still_collected_unchanged():
    """The `/download?file=` shape is a download endpoint, not a viewer: the
    resolution must not rewrite it."""
    from app.services.kb import discovery as disc

    html = '<html><body><a href="/download?file=report.pdf">x</a></body></html>'
    documents, _pages, _ = discovery.extract_targets(
        html, "https://site.example/i", "https://site.example/i", []
    )
    assert documents == ["https://site.example/download?file=report.pdf"]


# ----------------------------------------------------------------------
# Evidence assignment
# ----------------------------------------------------------------------
def _evidence(text: str, document_id: str = "doc1"):
    return narrative.Evidence(kind="fact", text=text, document_id=document_id)


def test_assignment_is_a_partition_when_the_pool_allows():
    # Three sections need at least MIN_SECTION_FACTS each; give the pool room,
    # and no item should then be shared.
    pool = [
        _evidence(f"Sanitation coverage in Kakuma rose to {60 + i} percent") for i in range(4)
    ] + [
        _evidence(f"The Kenya Refugee Act 2021 governs registration, clause {i}") for i in range(4)
    ] + [
        _evidence(f"Flooding constrains access to Kakuma, incident {i}") for i in range(4)
    ]
    sections = [
        {"key": "protection", "name": "Protection & Legal Landscape", "graph_sources": ["LegalFramework"]},
        {"key": "wash", "name": "Water Sanitation & Hygiene", "graph_sources": ["sanitation"]},
        {"key": "risk", "name": "Operational Risks", "graph_sources": ["flooding"]},
    ]

    assigned = narrative.assign(pool, sections)
    seen = [item.text for bucket in assigned.values() for item in bucket.items]

    assert len(seen) == len(set(seen)), "an item was given to two sections"
    assert all(len(bucket.items) >= narrative.MIN_SECTION_FACTS for bucket in assigned.values())


def test_assignment_starves_no_section_when_pool_allows():
    pool = [_evidence(f"Fact number {index} about settlements and services") for index in range(12)]
    sections = [
        {"key": "one", "name": "Section One"},
        {"key": "two", "name": "Section Two"},
        {"key": "three", "name": "Section Three"},
    ]

    assigned = narrative.assign(pool, sections)
    assert all(len(bucket.items) >= narrative.MIN_SECTION_FACTS for bucket in assigned.values())


def test_assignment_caps_a_greedy_section():
    # Every item mentions "operation", which only one section is named after.
    pool = [_evidence(f"operation detail {index}") for index in range(20)]
    sections = [
        {"key": "ops", "name": "Institutional Positioning Programme Portfolio Operation"},
        {"key": "wash", "name": "Sanitation"},
        {"key": "risk", "name": "Risks"},
    ]

    assigned = narrative.assign(pool, sections)
    ceiling = max(narrative.MIN_SECTION_FACTS + 1, (len(pool) // len(sections)) + 2)
    assert len(assigned["ops"].items) <= ceiling


def test_thin_pool_still_lets_every_section_write():
    # A pool smaller than sections x floor forces borrowing. Sections must still
    # reach a writable base: an empty section falls back to raw facts.
    pool = [_evidence("Flooding constrains access to Kakuma")]
    sections = [
        {"key": "one", "name": "Risks", "graph_sources": ["flooding"]},
        {"key": "two", "name": "Operations", "graph_sources": ["flooding"]},
    ]

    assigned = narrative.assign(pool, sections)
    assert all(bucket.items for bucket in assigned.values())


# ----------------------------------------------------------------------
# Discovery never ingests
# ----------------------------------------------------------------------
def test_crawler_never_emits_a_registry_status():
    """Surfacing a document is a proposal; ingestion is the curator's decision.

    Pinned because it is the rule most easily broken by a future refactor: an
    "auto-ingest after discovery" convenience would look harmless and would remove
    the one gate the whole review flow exists for. The crawler must not return a
    ``status`` field at all, so nothing can arrive pre-approved.
    """
    import socketserver
    import threading
    import functools

    from app.services.kb import discovery as disc

    root = _fixture_site_html()
    handler = functools.partial(_QuietHandler, directory=str(root))
    server = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        out = disc.discover(f"http://127.0.0.1:{port}/index.html", max_depth=1, max_fetches=5)
    finally:
        server.shutdown()

    assert out["candidates"], "fixture produced no candidates"
    for candidate in out["candidates"]:
        assert "status" not in candidate
        assert candidate.get("content_hash")


def _fixture_site_html():
    import pathlib
    import tempfile

    root = pathlib.Path(tempfile.mkdtemp())
    (root / "index.html").write_text(
        '<html><head><title>Index</title></head><body><a href="/doc.html">Doc</a></body></html>'
    )
    (root / "doc.html").write_text(
        '<html><head><title>Doc</title></head><body><p>Body text for discovery.</p></body></html>'
    )
    return root


class _QuietHandler(__import__("http.server", fromlist=["SimpleHTTPRequestHandler"]).SimpleHTTPRequestHandler):
    def log_message(self, *args):  # noqa: D401 - silence the fixture server
        return


# ----------------------------------------------------------------------
# Canonical links must not smuggle a foreign host into provenance
# ----------------------------------------------------------------------
def test_offsite_canonical_is_ignored():
    from app.services.kb import discovery as disc

    accepted, ignored = disc.safe_canonical(
        "https://staging.example-cdn.net/", "https://qatarfund.org.qa/"
    )
    assert accepted is None
    assert ignored == "https://staging.example-cdn.net/"


def test_same_site_canonical_is_accepted():
    from app.services.kb import discovery as disc

    accepted, ignored = disc.safe_canonical("/report.html", "https://site.example/index.html")
    assert accepted == "https://site.example/report.html"
    assert ignored is None


def test_www_variant_counts_as_the_same_site():
    from app.services.kb import discovery as disc

    accepted, _ = disc.safe_canonical("https://www.site.example/a", "https://site.example/b")
    assert accepted == "https://www.site.example/a"


def test_missing_canonical_is_not_an_error():
    from app.services.kb import discovery as disc

    assert disc.safe_canonical(None, "https://site.example/") == (None, None)


def test_same_site_host_comparison():
    from app.services.kb import discovery as disc

    assert disc.same_site("https://www.x.org/a", "https://x.org/b") is True
    assert disc.same_site("https://x.org/a", "https://y.org/a") is False
    assert disc.same_site("", "https://y.org/a") is False


# ----------------------------------------------------------------------
# Documents are found however the site references them
# ----------------------------------------------------------------------
HTML_PDF_SOURCES = """
<html><head>
  <link rel="alternate" type="application/pdf" href="/docs/linkrel.pdf">
</head><body>
  <a href="/docs/plain.pdf">plain</a>
  <a href="/download?file=report.pdf">query string</a>
  <a href="/download/123">extensionless</a>
  <a href="/docs/UPPER.PDF">uppercase</a>
  <iframe src="/docs/embedded.pdf"></iframe>
  <object data="/docs/object.pdf"></object>
  <embed src="/docs/embed.pdf">
  <a href="/page.html">a page</a>
</body></html>
"""


def _targets(html=HTML_PDF_SOURCES, seed="https://site.example/index.html", **kw):
    from app.services.kb import discovery as disc

    return discovery.extract_targets(html, seed, seed, [], **kw)


def test_pdf_links_are_found_in_every_reference_style():
    documents, pages, _ = _targets()
    joined = " ".join(documents).lower()
    for expected in (
        "/docs/plain.pdf",
        "/docs/linkrel.pdf",
        "/download?file=report.pdf",
        "/download/123",
        "/docs/upper.pdf",
        "/docs/embedded.pdf",
        "/docs/object.pdf",
        "/docs/embed.pdf",
    ):
        assert expected in joined, f"{expected} was not extracted"


def test_pages_and_documents_are_separated():
    documents, pages, _ = _targets()
    assert all("page.html" not in doc for doc in documents)
    assert any("page.html" in page for page in pages)


def test_document_links_are_ordered_before_pages():
    # The per-page budget must spend itself on documents first.
    links = []
    for _ in range(3):
        links.append("/nav/a.html")
    html = "<html><body>" + "".join(f'<a href="{l}">n</a>' for l in links)
    html += '<a href="/docs/late.pdf">doc</a></body></html>'
    from app.services.kb import discovery as disc

    documents, pages, _ = discovery.extract_targets(html, "https://site.example/i", "https://site.example/i", [])
    assert documents and "late.pdf" in documents[0]


def test_first_party_subdomain_document_is_allowed():
    from app.services.kb import discovery as disc

    html = '<html><body><a href="https://data.site.example/files/a.pdf">a</a></body></html>'
    documents, _, skipped = discovery.extract_targets(
        html, "https://site.example/i", "https://site.example/i", []
    )
    assert any("data.site.example" in d for d in documents)
    assert skipped == []


def test_foreign_host_document_is_reported_not_dropped():
    from app.services.kb import discovery as disc

    html = '<html><body><a href="https://some-cdn.example.net/a.pdf">a</a></body></html>'
    documents, _, skipped = discovery.extract_targets(
        html, "https://site.example/i", "https://site.example/i", []
    )
    assert documents == []
    assert any("some-cdn.example.net" in s for s in skipped)


def test_foreign_host_document_is_collected_when_allowlisted():
    from app.services.kb import discovery as disc

    html = '<html><body><a href="https://some-cdn.example.net/a.pdf">a</a></body></html>'
    documents, _, skipped = discovery.extract_targets(
        html,
        "https://site.example/i",
        "https://site.example/i",
        [],
        document_hosts=["some-cdn.example.net"],
    )
    assert any("some-cdn.example.net" in d for d in documents)
    assert skipped == []


def test_foreign_host_page_is_never_crawled():
    from app.services.kb import discovery as disc

    html = '<html><body><a href="https://other.example/page.html">x</a></body></html>'
    documents, pages, _ = discovery.extract_targets(
        html, "https://site.example/i", "https://site.example/i", []
    )
    assert documents == []
    assert pages == []


def test_host_comparison_ignores_the_port():
    from app.services.kb import discovery as disc

    assert disc._host("http://localhost:45049/x") == "localhost"
    assert disc.same_site("http://localhost:1/a", "http://localhost:2/b") is True


# ----------------------------------------------------------------------
# Pacing: a crawl must not hammer a site into rate limiting
# ----------------------------------------------------------------------
def test_pacer_enforces_a_minimum_interval():
    import time as _time
    from app.services.kb.discovery import Pacer

    pacer = Pacer(min_interval=0.05)
    start = _time.monotonic()
    for _ in range(5):
        pacer.wait()
    elapsed = _time.monotonic() - start
    assert elapsed >= 0.2, f"paced too fast: {elapsed:.3f}s for 5 slots at 50ms"


def test_pacer_slows_down_on_rate_limit():
    from app.services.kb.discovery import Pacer

    pacer = Pacer(min_interval=0.1)
    first = pacer.penalise()
    second = pacer.penalise()
    assert first >= 0.2
    assert second > first


def test_pacer_honours_retry_after():
    from app.services.kb.discovery import Pacer

    pacer = Pacer(min_interval=0.1, max_interval=10)
    assert pacer.penalise(3.0) >= 3.0


def test_pacer_backoff_is_capped():
    from app.services.kb.discovery import Pacer

    pacer = Pacer(min_interval=0.1, max_interval=1.0)
    for _ in range(50):
        pacer.penalise()
    assert pacer.interval <= 1.0


def test_robots_crawl_delay_is_read():
    from urllib.robotparser import RobotFileParser

    from app.services.kb.discovery import crawl_delay

    parser = RobotFileParser()
    parser.parse(["User-agent: *", "Crawl-delay: 2"])
    assert crawl_delay({"parser": parser}) == 2.0


def test_crawl_delay_clamped_and_absent():
    from urllib.robotparser import RobotFileParser

    from app.services.kb.discovery import crawl_delay

    parser = RobotFileParser()
    parser.parse(["User-agent: *", "Crawl-delay: 600"])
    assert crawl_delay({"parser": parser}) <= 10.0
    assert crawl_delay({"parser": None}) == 0.0


# ----------------------------------------------------------------------
# Resumable chunks: a run continues instead of restarting
# ----------------------------------------------------------------------
def test_resume_state_is_emitted_when_the_budget_runs_out(monkeypatch):
    """A truncated chunk must hand back its frontier.

    Without this, a background job that drains a site in chunks would restart the
    crawl from the seed every time and could never finish a large site — the same
    failure the synchronous run had, just slower.
    """
    import http.server
    import socketserver
    import threading
    import functools
    import pathlib
    import tempfile

    from app.services.kb import discovery as disc

    root = pathlib.Path(tempfile.mkdtemp())
    (root / "index.html").write_text(
        "<html><body>" + "".join(f'<a href="/p{i}.html">p</a>' for i in range(30)) + "</body></html>"
    )
    for i in range(30):
        (root / f"p{i}.html").write_text(f"<html><body>page {i}</body></html>")

    class Q(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            return

    server = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Q, directory=str(root)))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        first = disc.discover(
            f"{base}/index.html", max_depth=1, max_fetches=8, deadline_seconds=60
        )
        report = first["report"]
        assert report.get("truncated") is True, "a capped run must report truncation"
        state = report.get("resume_state")
        assert state, "no resume state handed back"
        assert state["pages"], "resume state has no pages left"
        assert report.get("remaining", 0) > 0

        # The next chunk picks up the frontier rather than re-crawling the seed.
        second = disc.discover(
            f"{base}/index.html", max_depth=1, max_fetches=8, deadline_seconds=60,
            resume_state=state,
        )
        assert second["report"].get("resumed") is True
        assert second["report"]["resumed_pages"] == len(state["pages"])
        # The seed page is not registered again by a resumed chunk.
        assert not any(c["url"].endswith("/index.html") for c in second["candidates"])
    finally:
        server.shutdown()


def test_resume_covers_the_site_across_chunks():
    """Chunk-by-chunk must reach the same documents as one long run."""
    import http.server
    import socketserver
    import threading
    import functools
    import pathlib
    import tempfile

    from app.services.kb import discovery as disc

    root = pathlib.Path(tempfile.mkdtemp())
    (root / "docs").mkdir()
    for i in range(6):
        (root / "docs" / f"d{i}.pdf").write_bytes(b"%PDF fake")
    (root / "index.html").write_text(
        "<html><body>"
        + "".join(f'<a href="/s{i}.html">s</a>' for i in range(6))
        + "".join(f'<a href="/docs/d{i}.pdf">pdf</a>' for i in range(6))
        + "</body></html>"
    )
    for i in range(6):
        (root / f"s{i}.html").write_text(f"<html><body><a href='/docs/d{i}.pdf'>d</a></body></html>")

    class Q(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            return

    server = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Q, directory=str(root)))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    try:
        found = set()
        state = None
        for _ in range(12):
            out = disc.discover(
                f"{base}/index.html", max_depth=1, max_fetches=4,
                deadline_seconds=60, resume_state=state,
            )
            found |= {c["url"] for c in out["candidates"] if c["url"].endswith(".pdf")}
            state = out["report"].get("resume_state")
            if not state:
                break
        assert len(found) == 6, f"expected 6 PDFs across chunks, got {len(found)}"
    finally:
        server.shutdown()


def test_a_link_label_is_captured_for_documents():
    """The page's own words for a file are kept, not just its URL.

    A PDF has no title of its own — no <title>, often no document metadata — so
    the registry fell back to the filename, which on a real site is a slug or a
    UUID. "Kenya WASH evaluation 2024" is what a curator recognises.
    """
    html = """
    <html><body>
      <a href="/files/report-final-v3-2.pdf">Kenya WASH evaluation 2024</a>
      <a href="/files/brochure.pdf"><img src="x.png" alt=""/></a>
      <a href="/files/titled.pdf" title="Annual review">Download</a>
    </body></html>
    """
    labels: dict = {}
    documents, _pages, _skipped = discovery.extract_targets(
        html, "https://site.example/", "https://site.example/", [], labels=labels
    )
    assert "https://site.example/files/report-final-v3-2.pdf" in documents
    assert labels["https://site.example/files/report-final-v3-2.pdf"] == "Kenya WASH evaluation 2024"
    # An image-only link has no text, so `title` is used instead.
    assert labels.get("https://site.example/files/titled.pdf") == "Annual review"
    # An image-only link with no title simply has no label; nothing is invented.
    assert "https://site.example/files/brochure.pdf" not in labels or not labels[
        "https://site.example/files/brochure.pdf"
    ]


def test_labels_are_optional_and_do_not_change_the_old_contract():
    """Ten call sites unpack three values; adding labels must not break them."""
    html = '<a href="/a.pdf">Label</a>'
    documents, pages, skipped = discovery.extract_targets(
        html, "https://site.example/", "https://site.example/", []
    )
    assert documents == ["https://site.example/a.pdf"]
    assert pages == [] and skipped == []


def test_ocr_output_keeps_its_page_and_line_structure():
    """A flattened scan cannot be chunked or extracted from.

    OCR pages used to be joined with spaces and whitespace-collapsed, so a
    20-page scan arrived as a single paragraph: no heading, no paragraph break,
    and therefore one enormous chunk. Page boundaries survive as blank lines.
    """
    pages = [
        "REPORT HEADER\nCoverage reached 80 percent.",
        "Latrine coverage improved across three districts.",
    ]
    text = discovery.ocr_pages_to_text(pages)
    assert "\n\n" in text
    assert text.split("\n\n")[0] == "REPORT HEADER\nCoverage reached 80 percent."


def test_ocr_text_becomes_more_than_one_paragraph():
    pages = [
        "Coverage reached 80 percent across the region. The programme continued.",
        "Latrine coverage improved. Funding gaps remained in two districts.",
    ]
    markdown = discovery.plain_text_to_markdown(discovery.ocr_pages_to_text(pages))
    assert markdown.count("\n\n") >= 1
    assert "Latrine coverage" in markdown
