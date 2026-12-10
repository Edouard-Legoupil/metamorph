"""One document, one set of embeddings, every source that included it.

The requirement has two halves and they pull in opposite directions:

* the same bytes must not be embedded twice, however many times they are found;
* a source that included those bytes must still be recorded, or it looks as
  though its crawl found nothing.

The tests below pin both, and the second one is the interesting case: it is easy
to satisfy "don't duplicate" by throwing the second source away, which is exactly
what the previous code did.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

TEXT = (
    "# Kenya WASH review\n\nCoverage rose in 2024 by twelve percent across the "
    "region, and households reported better access to water and sanitation.\n"
)


@pytest.fixture()
def kb(tmp_path, monkeypatch):
    from app.models.sql.kb import KBBase, KBInstance, KBReferenceSite

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="KB", slug="kb", database_name="kb")
    db.add(instance)
    db.commit()
    db.refresh(instance)

    from app.services.kb import service

    monkeypatch.setattr(service, "_mirror_version", lambda inst: None)
    try:
        yield db, instance, KBReferenceSite
    finally:
        db.close()
        engine.dispose()


def _site(db, instance, KBReferenceSite, name, url):
    site = KBReferenceSite(instance_id=instance.id, name=name, url=url)
    db.add(site)
    db.commit()
    db.refresh(site)
    return site


def _register(db, instance, site, *, url="https://a.example/report", text=TEXT, title="Report"):
    from app.services.kb import service

    return service.upsert_candidate(
        db,
        instance,
        site,
        {
            "title": title,
            "url": url,
            "canonical_url": url,
            "content_text": text,
            "content_type": "application/pdf",
            "status": "validated",
        },
        actor="test",
    )


# ----------------------------------------------------------------------
# One document per content
# ----------------------------------------------------------------------
def test_the_same_bytes_from_two_sources_are_one_document(kb):
    db, instance, Site = kb
    a = _site(db, instance, Site, "Site A", "https://a.example/")
    b = _site(db, instance, Site, "Site B", "https://b.example/")

    first = _register(db, instance, a, url="https://a.example/report.pdf")
    second = _register(db, instance, b, url="https://b.example/report.pdf")

    assert first.id == second.id, "identical content must not create a second row"

    from app.models.sql.kb import KBRegistryDocument

    assert db.query(KBRegistryDocument).count() == 1


def test_both_sources_are_recorded_for_that_one_document(kb):
    """The half that the old code got wrong: the second source vanished."""
    db, instance, Site = kb
    a = _site(db, instance, Site, "Site A", "https://a.example/")
    b = _site(db, instance, Site, "Site B", "https://b.example/")

    document = _register(db, instance, a, url="https://a.example/report.pdf")
    _register(db, instance, b, url="https://b.example/report.pdf")

    from app.services.kb import service

    sources = service.document_sources(db, instance.id, document.id)
    assert {s["site_name"] for s in sources} == {"Site A", "Site B"}
    # Each source keeps its own address for the same bytes.
    assert {s["url"] for s in sources} == {
        "https://a.example/report.pdf",
        "https://b.example/report.pdf",
    }


def test_a_recrawl_of_the_same_source_does_not_add_a_second_link(kb):
    db, instance, Site = kb
    a = _site(db, instance, Site, "Site A", "https://a.example/")

    document = _register(db, instance, a)
    _register(db, instance, a)  # same crawl again

    from app.services.kb import service

    assert len(service.document_sources(db, instance.id, document.id)) == 1


def test_a_document_with_no_source_records_a_sourceless_link(kb):
    db, instance, Site = kb
    document = _register(db, instance, None)

    from app.services.kb import service

    sources = service.document_sources(db, instance.id, document.id)
    assert len(sources) == 1
    assert sources[0]["site_id"] is None


def test_a_changed_file_from_a_new_source_links_the_new_version_too(kb):
    """Same URL, different bytes: a new version, and the new source still counts."""
    db, instance, Site = kb
    a = _site(db, instance, Site, "Site A", "https://a.example/")
    b = _site(db, instance, Site, "Site B", "https://b.example/")

    document = _register(db, instance, a, url="https://a.example/report.pdf")
    _register(
        db, instance, b,
        url="https://a.example/report.pdf",
        text=TEXT + "\n\nA revised 2025 edition with updated figures.\n",
    )

    from app.services.kb import service

    sources = service.document_sources(db, instance.id, document.id)
    assert {s["site_name"] for s in sources} == {"Site A", "Site B"}


# ----------------------------------------------------------------------
# Filtering by source uses membership, not the single legacy column
# ----------------------------------------------------------------------
def test_both_sources_list_the_document(kb):
    db, instance, Site = kb
    a = _site(db, instance, Site, "Site A", "https://a.example/")
    b = _site(db, instance, Site, "Site B", "https://b.example/")

    document = _register(db, instance, a)
    _register(db, instance, b)

    from app.services.kb import service

    from_a = service.list_documents(db, instance.id, site_id=a.id)
    from_b = service.list_documents(db, instance.id, site_id=b.id)
    assert [d["id"] for d in from_a] == [document.id]
    assert [d["id"] for d in from_b] == [document.id]


def test_the_list_reports_how_many_sources_found_it(kb):
    db, instance, Site = kb
    a = _site(db, instance, Site, "Site A", "https://a.example/")
    b = _site(db, instance, Site, "Site B", "https://b.example/")
    _register(db, instance, a)
    _register(db, instance, b)

    from app.services.kb import service

    listed = service.list_documents(db, instance.id)
    assert listed[0]["source_count"] == 2
    assert {s["site_name"] for s in listed[0]["sources"]} == {"Site A", "Site B"}


def test_a_sourceless_filter_excludes_documents_that_have_a_source(kb):
    db, instance, Site = kb
    a = _site(db, instance, Site, "Site A", "https://a.example/")
    _register(db, instance, a, url="https://a.example/one.pdf")
    _register(db, instance, None, url="upload:direct/two.pdf", text=TEXT + "\n\nDifferent bytes.\n")

    from app.services.kb import service

    none = service.list_documents(db, instance.id, site_id="none")
    assert len(none) == 1
    assert none[0]["source_count"] == 1
    assert none[0]["sources"][0]["site_id"] is None


# ----------------------------------------------------------------------
# Embedding work happens once
# ----------------------------------------------------------------------
def test_the_same_document_is_not_embedded_a_second_time(kb, monkeypatch):
    """Counting is identity when content is unchanged.

    The first ingest embeds; the second must skip before reaching the embedding
    call, not after — otherwise the cost is already paid.
    """
    db, instance, Site = kb
    site = _site(db, instance, Site, "Site A", "https://a.example/")
    document = _register(db, instance, site)

    # Counted at `store_embedding`, which is the call that actually pays for an
    # embedding: patching it *and* embed_text would count nothing, because
    # store_embedding is what invokes embed_text.
    calls = []

    from app.services.kb import vectors

    monkeypatch.setattr(
        vectors, "store_embedding", lambda db, **k: (calls.append(k.get("content")), "embedded")[1]
    )
    monkeypatch.setattr(vectors, "delete_document", lambda *a, **k: None)

    from app.services.kb import service

    first = service.ingest_document(db, instance, document, actor="test")
    assert first["status"] == "ingested"
    embedded_first = len(calls)
    assert embedded_first > 0, "the first ingest must embed"

    # A second source finds the same bytes: still one document, still one ingest.
    _register(db, instance, site, url="https://a.example/report.pdf")
    second = service.ingest_document(db, instance, document, actor="test")

    assert second.get("skipped") is True
    assert second.get("reason", "").startswith("content unchanged")
    assert len(calls) == embedded_first, "the second ingest must not embed again"


def test_changed_content_still_re_embeds(kb, monkeypatch):
    """The guard must not become "never re-ingest"."""
    db, instance, Site = kb
    site = _site(db, instance, Site, "Site A", "https://a.example/")
    document = _register(db, instance, site)

    calls = []
    from app.services.kb import vectors

    monkeypatch.setattr(
        vectors, "store_embedding", lambda db, **k: (calls.append(k.get("content")), "embedded")[1]
    )
    monkeypatch.setattr(vectors, "delete_document", lambda *a, **k: None)

    from app.services.kb import service

    service.ingest_document(db, instance, document, actor="test")
    before = len(calls)

    # The document changed on the source: new bytes, new hash, must re-embed.
    document.content_text = TEXT + "\n\nRevised figures for 2025 across both camps.\n"
    from app.services.kb.service import content_hash

    document.content_hash = content_hash(document.content_text)
    db.commit()

    service.ingest_document(db, instance, document, actor="test")
    assert len(calls) > before, "a changed document must be embedded again"
