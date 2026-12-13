"""Extracted content is Markdown, and the preview has every metadata field.

Two defects this covers, both visible in one place — the document preview:

1. **The body was flattened.** `_clean` collapsed every run of whitespace,
   newlines included, so a 91-page PDF became a single paragraph. Chunking splits
   on `## ` and extraction reads `#`, `|` and `- `, so neither could ever see the
   structure the document had. "Extracted content" was unreadable, and section
   typing could only answer "other".
2. **The preview showed almost no metadata.** Everything a curator needs was
   already stored — split between columns, `crawl_metadata`, the graph and the
   chunk table — but the panel rendered a snippet and three badges.
"""

from __future__ import annotations

import io
import os
import uuid

import pytest

from app.services.kb import markdown as md

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")


# ----------------------------------------------------------------------
# Converters
# ----------------------------------------------------------------------

HTML = """
<html><body><nav>menu that must not appear</nav>
<main>
  <h1>Kenya WASH Review</h1>
  <p>Coverage rose in <strong>2024</strong>.</p>
  <h2>Findings</h2>
  <ul><li>Latrines +12%</li><li>Water points rehabilitated</li></ul>
  <h2>Budget</h2>
  <table><tr><th>Item</th><th>USD</th></tr><tr><td>Pumps</td><td>40,000</td></tr></table>
  <p>See <a href="https://example.org/r">the report</a>.</p>
</main></body></html>
"""


def test_html_keeps_headings_lists_and_tables():
    out, parser, note = md.to_markdown(HTML.encode(), "text/html", "page.html")
    assert parser == "html"
    assert note is None
    assert "# Kenya WASH Review" in out
    assert "## Findings" in out
    assert "- Latrines +12%" in out
    assert "- Water points rehabilitated" in out
    # A table stays a table: a header row and a separator are what make it one.
    assert "| Item | USD |" in out
    assert "| --- | --- |" in out
    assert "[the report](https://example.org/r)" in out


def test_html_drops_navigation_and_keeps_inline_spacing():
    out, _parser, _note = md.to_markdown(HTML.encode(), "text/html", "page.html")
    assert "menu that must not appear" not in out
    # "rose in **2024**" — the space before the bold run must survive, or the
    # rendered text reads "rose in2024".
    assert "in **2024**" in out
    assert "in**" not in out


def test_docx_uses_paragraph_styles_for_structure():
    from docx import Document as DocxDocument

    document = DocxDocument()
    document.add_heading("Kenya WASH Review", level=1)
    document.add_paragraph("Coverage rose in 2024.")
    document.add_heading("Findings", level=2)
    document.add_paragraph("Latrines +12%", style="List Bullet")
    document.add_paragraph("Water points rehabilitated", style="List Bullet")
    document.add_heading("Budget", level=2)
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Item"
    table.cell(0, 1).text = "USD"
    table.cell(1, 0).text = "Pumps"
    table.cell(1, 1).text = "40,000"
    buffer = io.BytesIO()
    document.save(buffer)

    out, parser, note = md.to_markdown(
        buffer.getvalue(),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "review.docx",
    )
    assert parser == "docx"
    assert note is None
    assert "# Kenya WASH Review" in out
    assert "## Findings" in out
    assert "## Budget" in out
    # Two adjacent bullets are one list, not two paragraphs with a gap.
    assert "- Latrines +12%\n- Water points rehabilitated" in out
    assert "| Item | USD |" in out


def test_markdown_that_is_already_markdown_is_passed_through():
    source = "# Title\n\n- one\n- two\n"
    out, parser, _note = md.to_markdown(source.encode(), "text/markdown", "x.md")
    assert parser == "markdown"
    assert out == source


def test_a_pdf_with_no_text_layer_is_reported_not_silently_empty():
    out, parser, note = md.to_markdown(b"%PDF-1.4 not really a pdf", "application/pdf", "x.pdf")
    assert out == ""
    assert parser == "none"
    assert note, "a PDF that cannot be read must say why"


def test_a_spreadsheet_becomes_one_table_per_sheet():
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Budget"
    sheet.append(["Item", "USD"])
    sheet.append(["Pumps", 40000])
    buffer = io.BytesIO()
    workbook.save(buffer)

    out, parser, note = md.to_markdown(
        buffer.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "budget.xlsx",
    )
    assert parser == "xlsx"
    assert note is None
    assert "## Budget" in out
    assert "| Item | USD |" in out
    assert "| Pumps | 40000 |" in out


def test_plain_text_keeps_paragraph_breaks():
    out, parser, _note = md.to_markdown(
        b"First paragraph.\n\nSecond paragraph.", "text/plain", "x.txt"
    )
    assert parser == "text"
    assert "First paragraph.\n\nSecond paragraph." in out


# ----------------------------------------------------------------------
# Metadata in the document detail
# ----------------------------------------------------------------------

@pytest.fixture()
def instance_env():
    if not BASE_URL:
        pytest.skip("KB_TEST_DATABASE_URL not set")
    os.environ["DATABASE_URL"] = BASE_URL
    os.environ.setdefault("KB_INSTANCES_DIR", "/tmp/kb-test-instances")
    os.environ.setdefault("KB_DISCOVERY_SCHEDULER", "off")
    os.environ.setdefault("KB_EXTRACTION_MODE", "rules")

    from app.database import init_db
    from app.services.kb import provisioning
    from app.services.kb.session import instance_session

    init_db()
    instance = provisioning.create_instance(
        f"Markdown test {uuid.uuid4().hex[:8]}", "integration test instance"
    )
    yield instance, instance_session
    try:
        provisioning.delete_instance(instance.id, hard=True)
    except Exception:
        pass


def test_the_detail_reports_inherited_and_created_metadata(instance_env):
    instance, instance_session = instance_env
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        site = service.add_site(
            db, local, {"name": "Example", "url": "https://example.org"}, actor="test"
        )
        from app.models.sql.kb import KBReferenceSite

        site_row = db.get(KBReferenceSite, site["id"])
        document = service.upsert_candidate(
            db,
            local,
            site_row,
            {
                "title": "Kenya overview",
                "canonical_url": "https://example.org/kenya",
                "content_type": "text/html",
                "content_text": "## Country: Kenya\n\nKenya is a country in East Africa.\n",
                "status": "validated",
                "crawl_metadata": {"parser_used": "html", "bytes": 1200, "kind": "html"},
            },
            actor="test",
        )
        db.commit()
        service.ingest_document(db, local, document, actor="test")
        db.commit()

        outcome = service.document_detail(db, local.id, document.id)
        inherited = {field["key"]: field for field in outcome["metadata"]["inherited"]}
        created = {field["key"]: field for field in outcome["metadata"]["created"]}

        # Inherited: what we received.
        assert inherited["title"]["value"] == "Kenya overview"
        assert inherited["content_type"]["value"] == "text/html"
        assert inherited["canonical_url"]["link"] == "https://example.org/kenya"
        assert inherited["parser_used"]["value"] == "html"
        assert inherited["content_hash"]["value"]
        # A reference is resolved to its name, not left as an id.
        assert "Example" in inherited["sources"]["value"]

        # Created: what the pipeline derived.
        assert created["chunks"]["value"] >= 1
        assert created["extraction_state"]["value"]
        assert created["extraction_version"]["value"] >= 1

        # Absent rather than null: a field that was never recorded is a different
        # fact from one recorded as empty, and only the first is a bug. This
        # document was never fetched over HTTP, so there is no status to show.
        assert "http_status" not in inherited
        assert "fetched_at" not in inherited
        # A field the source genuinely has no value for is still present, so a
        # reader can tell "no language declared" from "we never looked".
        assert "language" in inherited
        assert inherited["language"]["value"] is None


def test_the_detail_links_the_documents_graph_entities(instance_env):
    instance, instance_session = instance_env
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        document = service.upsert_candidate(
            db,
            local,
            None,
            {
                "title": "Kenya again",
                "canonical_url": "upload:kenya.html",
                "content_type": "text/html",
                "content_text": "## Country: Kenya\n\n| Name | ISO3 |\n|---|---|\n| Kenya | KEN |\n",
                "status": "validated",
            },
            actor="test",
        )
        db.commit()
        # ingest_and_index_document is the supported path: extraction reads
        # extraction facts from crawl_metadata, and index_document refuses a
        # document that is not yet ingested.
        service.ingest_and_index_document(db, local, document.id, actor="test")
        db.commit()

        outcome = service.document_detail(db, local.id, document.id)
        graph = outcome["metadata"]["graph"]
        assert graph["entities_in_graph"] >= 1, outcome["metadata"]
        assert "Country" in graph["entity_types"], graph


# ----------------------------------------------------------------------
# Originals: retained, linked, re-converted
# ----------------------------------------------------------------------


def test_an_uploaded_original_is_retained_and_linked(instance_env, tmp_path, monkeypatch):
    """The file survives the import, and the registry points at it."""
    monkeypatch.setenv("KB_ORIGINALS_DIR", str(tmp_path))
    instance, instance_session = instance_env
    from app.services.kb import uploads

    stored = uploads.store_original(
        instance.id, "a" * 64, "Kenya review.docx", b"PK\x03\x04 pretend docx"
    )
    assert stored.startswith("a" * 32)
    assert stored.endswith(".docx"), stored
    path = uploads.original_path(instance.id, stored)
    assert path and os.path.exists(path)
    assert open(path, "rb").read() == b"PK\x03\x04 pretend docx"
    # Content-addressed: storing the same bytes again does not make a second file.
    again = uploads.store_original(
        instance.id, "a" * 64, "Different name.docx", b"PK\x03\x04 pretend docx"
    )
    assert again == stored


def test_the_original_link_distinguishes_a_website_from_an_upload(instance_env):
    instance, instance_session = instance_env
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        web = service.upsert_candidate(
            db,
            local,
            None,
            {
                "title": "Kenya overview",
                "canonical_url": "https://example.org/kenya",
                "content_type": "text/html",
                "content_text": "Kenya is a country.",
                "status": "candidate",
            },
            actor="test",
        )
        db.commit()
        link = service.document_original_link(local.id, web)
        assert link["kind"] == "website"
        assert link["url"] == "https://example.org/kenya"
        assert link["available"] is True

    # An upload with no retained file: linked, but not available, and saying so.
    with instance_session(instance.id) as (local, db):
        up = service.upsert_candidate(
            db,
            local,
            None,
            {
                "title": "Field note",
                "canonical_url": "upload:shape/note.docx",
                "content_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "content_text": "Field note body.",
                "status": "candidate",
            },
            actor="test",
        )
        db.commit()
        link = service.document_original_link(local.id, up)
        assert link["kind"] == "upload"
        assert link["available"] is False, "no file was ever retained for this row"
        assert link["url"].endswith(f"/documents/{up.id}/original")


def test_reconversion_replaces_flat_text_with_markdown(instance_env, tmp_path, monkeypatch):
    """The repair path: given the file again, the document gains structure."""
    monkeypatch.setenv("KB_ORIGINALS_DIR", str(tmp_path))
    import io

    from docx import Document as DocxDocument

    instance, instance_session = instance_env
    from app.services.kb import service

    document = DocxDocument()
    document.add_heading("Kenya WASH Review", level=1)
    document.add_paragraph("Coverage rose.")
    document.add_heading("Findings", level=2)
    document.add_paragraph("Latrines +12%", style="List Bullet")
    buffer = io.BytesIO()
    document.save(buffer)
    raw = buffer.getvalue()

    with instance_session(instance.id) as (local, db):
        # A document as the old pipeline would have stored it: flattened text,
        # no parser recorded, ingested.
        doc = service.upsert_candidate(
            db,
            local,
            None,
            {
                "title": "Kenya WASH Review",
                "canonical_url": "upload:shape/kenya-wash.docx",
                "content_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "content_text": "Kenya WASH Review Coverage rose. Findings Latrines +12%",
                "status": "validated",
            },
            actor="test",
        )
        db.commit()
        assert service.needs_reconversion(doc) is True
        document_id = doc.id

        outcome = service.upgrade_from_original(
            db,
            local,
            doc,
            raw,
            "kenya-wash.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            actor="test",
        )
        assert outcome["upgraded"] is True, outcome
        assert outcome["parser_used"] == "docx"

        db.expire_all()
        upgraded_doc = db.get(service.KBRegistryDocument, document_id)
        text = upgraded_doc.content_text or ""
        assert text.startswith("# Kenya WASH Review"), text
        assert "## Findings" in text
        assert "- Latrines +12%" in text
        # Identity is unchanged: same row, same sources, same place in the registry.
        assert upgraded_doc.id == document_id
        assert service.needs_reconversion(upgraded_doc) is False
        # And it is genuinely re-ingested, not just re-texted.
        assert upgraded_doc.status == "ingested"


def test_a_feed_is_converted_rather_than_dropped():
    """`application/rss+xml` had no converter, so every feed stayed flat.

    A site's RSS index is ingested as a document by design — it is how the
    crawler mines a site's own publication list — and it is neither `text/*` nor a
    PDF, so it matched no branch and returned empty. 22 documents in the live
    registry were in that state.
    """
    feed = b"""<?xml version="1.0" encoding="utf-8"?>
    <rss version="2.0"><channel>
      <title>ReliefWeb - Disasters</title>
      <description>Latest disaster updates</description>
      <item><title>Floods in Niger</title><link>https://example.org/1</link></item>
    </channel></rss>"""
    out, parser, note = md.to_markdown(feed, "application/rss+xml", "disasters.xml")
    # A feed is XML with repeated records, so it gets the XML converter rather
    # than the plain-text branch: each item becomes a field list under one
    # heading, and the channel's title names the section.
    assert parser == "xml"
    assert note is None
    assert "## ReliefWeb - Disasters" in out
    assert "Floods in Niger" in out
    assert "https://example.org/1" in out


def test_needs_reconversion_is_about_the_recorded_converter(instance_env):
    """The condition is "no parser was recorded", not "the text looks flat".

    Every document ingested before the Markdown converters has no `parser_used`.
    Testing the text instead would also match a genuinely short document, and
    would re-fetch documents that were always fine.
    """
    instance, instance_session = instance_env
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        legacy = service.upsert_candidate(
            db,
            local,
            None,
            {
                "title": "Legacy",
                "canonical_url": "upload:shape/legacy.html",
                "content_type": "text/html",
                "content_text": "One flat line of old text.",
                "status": "candidate",
            },
            actor="test",
        )
        modern = service.upsert_candidate(
            db,
            local,
            None,
            {
                "title": "Modern",
                "canonical_url": "upload:shape/modern.html",
                "content_type": "text/html",
                "content_text": "# Heading\n\nBody.",
                "status": "candidate",
                "crawl_metadata": {"parser_used": "html"},
            },
            actor="test",
        )
        db.commit()
        assert service.needs_reconversion(legacy) is True
        assert service.needs_reconversion(modern) is False


# ----------------------------------------------------------------------
# XML: record files, not prose
# ----------------------------------------------------------------------
_ACTIVITIES = b"""<?xml version="1.0" encoding="utf-8"?>
<iati-activities version="2.03">
  <iati-activity default-currency="USD">
    <iati-identifier>XM-DAC-41121-2025-AME-RB</iati-identifier>
    <title>
      <narrative xml:lang="en">Regional Bureau for the Americas (2025)</narrative>
      <narrative xml:lang="fr">Bureau regional pour les Ameriques (2025)</narrative>
    </title>
    <sector code="72010" percentage="73.26" vocabulary="1">
      <narrative>Material relief assistance and services</narrative>
    </sector>
    <sector code="93010" percentage="26.74" vocabulary="1">
      <narrative>Refugees' rights</narrative>
    </sector>
    <budget status="2" type="1">
      <period-start iso-date="2025-01-01"/>
      <value currency="USD" value-date="2025-12-31">17397020</value>
    </budget>
  </iati-activity>
  <iati-activity default-currency="USD">
    <iati-identifier>XM-DAC-41121-2025-GREECE</iati-identifier>
    <title><narrative xml:lang="en">UNHCR operation in Greece (2025)</narrative></title>
    <location ref="GRC">
      <name><narrative xml:lang="en">Greece</narrative></name>
      <point srsName="http://www.opengis.net/def/crs/EPSG/0/4326"><pos>37.9 23.7</pos></point>
    </location>
  </iati-activity>
</iati-activities>"""


def test_xml_becomes_one_section_per_record():
    """124 activities were one paragraph of tags before this.

    The plain-text branch collapsed a 7.7 MB file into a single block, so the
    chunker could not split it and extraction saw no sentences — and 97% of it
    was then dropped by the prose ceiling without a word.
    """
    out, parser, note = md.to_markdown(_ACTIVITIES, "text/xml", "activities.xml")

    assert parser == "xml"
    assert note is None
    assert out.count("\n## ") == 2
    assert "## Regional Bureau for the Americas (2025)" in out
    assert "## UNHCR operation in Greece (2025)" in out
    # The identifier is what a curator searches by, and the English title heads
    # the section rather than five translations concatenated.
    assert "XM-DAC-41121-2025-AME-RB" in out
    assert "Bureau regional pour les Ameriques (2025)" in out


def test_xml_keeps_attributes_because_they_are_the_units():
    """A sector without its code, or a value without its currency, is not a fact."""
    out, _parser, _note = md.to_markdown(_ACTIVITIES, "text/xml", "activities.xml")

    assert "code: 72010" in out
    assert "percentage: 73.26" in out
    assert "currency: USD" in out
    assert "value-date: 2025-12-31" in out
    assert "- **value**" in out and "17397020" in out


def test_xml_repeated_groups_get_a_count_and_a_heading():
    out, _parser, _note = md.to_markdown(_ACTIVITIES, "text/xml", "activities.xml")

    assert "### sector (2)" in out
    # The record label is repeated in the group heading: the chunker splits on
    # headings and does not carry the parent down, so a chunk taken mid-record
    # would otherwise not say which activity it belongs to.
    assert "### sector (2) — Regional Bureau for the Americas (2025)" in out


def test_malformed_xml_becomes_text_and_says_structure_was_lost():
    """Never claim a conversion that did not happen."""
    broken = b"<root><item>Water coverage in Kakuma</item>"
    out, parser, note = md.to_markdown(broken, "text/xml", "broken.xml")

    assert parser == "text"
    assert "Water coverage in Kakuma" in out
    assert note and "structure" in note.lower()


def test_a_ceiling_stops_at_a_record_boundary(monkeypatch):
    """Dropping records is allowed; truncating one in half is not."""
    monkeypatch.setattr(md, "XML_MAX_CHARS", 900)
    out, parser, note = md.to_markdown(_ACTIVITIES, "text/xml", "activities.xml")

    assert parser == "xml"
    assert note and "of 2 record(s)" in note
    # Whatever it kept is complete: no section ends mid-field.
    assert "\n## " in out
    assert "XM-DAC-41121-2025-AME-RB" in out


def test_an_xml_document_is_not_cut_at_the_prose_ceiling():
    """8.6M characters of activities kept only the first three activities.

    The 200k ceiling is right for prose and wrong for a record file, where every
    record is a distinct fact.
    """
    from app.services.kb import discovery

    body = "## record\n\n" + ("- **field**: value\n" * 40_000)
    capped, parser, note = discovery._capped(body, "xml", None)

    assert parser == "xml"
    assert len(capped) > discovery.MAX_TEXT_CHARS
    assert note is None


def test_prose_truncation_is_reported_rather_than_silent():
    from app.services.kb import discovery

    body = "x" * (discovery.MAX_TEXT_CHARS + 10)
    capped, _parser, note = discovery._capped(body, "html", None)

    assert len(capped) == discovery.MAX_TEXT_CHARS
    assert note and "truncated" in note
