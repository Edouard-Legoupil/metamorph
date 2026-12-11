"""Text PostgreSQL will actually accept, and a batch that survives one bad file.

The failure these cover, measured on a real upload:

    ValueError: A string literal cannot contain NUL (0x00) characters

Extracted PDF text carried a NUL — a malformed glyph or a broken font mapping —
PostgreSQL refused the INSERT, and because the import commits once at the end,
**every** document rolled back. The curator saw a failed job and no source, after
a five-gigabyte transfer. Two independent defects, two independent fixes:

* the text is sanitised at the persistence boundary, so an unrepresentable
  character costs the character and not the report;
* each document is written inside a savepoint, so a failure costs that document
  and not the batch.
"""

from __future__ import annotations

import io
import zipfile

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

TEXT = (
    "# Findings\n\nCoverage rose in 2024 by twelve percent across the region, and "
    "households reported better access to water and sanitation services.\n"
)
# What a mangled PDF actually yields: a NUL in the middle of real prose.
NUL_TEXT = "# Report on access\n\nCoverage rose by 12\x00% across the region.\n"


@pytest.fixture()
def kb(tmp_path, monkeypatch):
    from app.models.sql.kb import KBBase, KBInstance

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
        yield db, instance
    finally:
        db.close()
        engine.dispose()


# ----------------------------------------------------------------------
# Sanitisation
# ----------------------------------------------------------------------
def test_a_nul_is_removed_and_the_rest_of_the_text_survives():
    from app.services.kb.service import sanitise_text

    cleaned = sanitise_text("Coverage rose by 12\x00% across the region.")
    assert "\x00" not in cleaned
    # The evidence around the bad character is kept: dropping the whole document
    # would lose a real finding over one malformed glyph.
    assert cleaned == "Coverage rose by 12% across the region."


def test_newlines_and_tabs_are_kept():
    """Whitespace is structure in a document; only the non-whitespace controls go."""
    from app.services.kb.service import sanitise_text

    assert sanitise_text("a\nb\tc\r\nd") == "a\nb\tc\r\nd"


def test_other_control_characters_are_removed():
    from app.services.kb.service import sanitise_text

    cleaned = sanitise_text("before\x01\x02\x1f after\x7f")
    assert cleaned == "before after"


def test_none_and_empty_are_safe():
    from app.services.kb.service import sanitise_text

    assert sanitise_text(None) == ""
    assert sanitise_text("") == ""


def test_whole_file_of_control_characters_becomes_empty_not_an_error():
    from app.services.kb.service import sanitise_text

    assert sanitise_text("\x00\x01\x02") == ""


# ----------------------------------------------------------------------
# Through the write path
# ----------------------------------------------------------------------
def test_a_document_with_a_nul_is_stored_without_it(kb):
    """The stored text and its hash must agree, so a re-crawl of the same
    document keeps the same identity."""
    db, instance = kb
    from app.services.kb import service

    doc = service.upsert_candidate(
        db,
        instance,
        None,
        {
            "title": "Access report",
            "url": "https://x.test/report",
            "content_text": NUL_TEXT,
            "content_type": "application/pdf",
        },
        actor="test",
    )
    assert "\x00" not in (doc.content_text or "")
    assert doc.content_hash == service.content_hash(doc.content_text)


def test_the_same_text_with_and_without_a_nul_has_the_same_hash(kb):
    """Otherwise a re-extraction that happens not to emit the glyph would create
    a duplicate document instead of recognising the original."""
    db, instance = kb
    from app.services.kb import service

    one = service.content_hash(service.sanitise_text(NUL_TEXT))
    two = service.content_hash(service.sanitise_text(NUL_TEXT.replace("\x00", "")))
    assert one == two


def test_a_nul_in_the_title_is_removed_too(kb):
    db, instance = kb
    from app.services.kb import service

    doc = service.upsert_candidate(
        db,
        instance,
        None,
        {
            "title": "Report\x00one",
            "url": "https://x.test/t",
            "content_text": TEXT,
            "content_type": "application/pdf",
        },
        actor="test",
    )
    assert "\x00" not in doc.title


def test_a_manual_edit_with_a_nul_stores_clean_text_with_a_matching_hash(kb, monkeypatch):
    db, instance = kb
    from app.services.kb import service, vectors

    # An edit drops any embedding, which lives in the legacy embeddings table —
    # outside the KB schema these unit tests build. The vector side is not what
    # this test is about.
    monkeypatch.setattr(vectors, "delete_document", lambda *a, **k: None)

    doc = service.upsert_candidate(
        db,
        instance,
        None,
        {"title": "t", "url": "https://x.test/e", "content_text": TEXT},
        actor="test",
    )
    updated = service.edit_document_content(
        db, instance, doc.id, f"{TEXT}\n\nRevised \x00 figures.\n", actor="curator"
    )
    # The service returns `{"document": {...}, ...}`.
    payload = updated["document"]
    text = payload["content_text"]
    assert "\x00" not in text
    assert payload["content_hash"] == service.content_hash(text)


# ----------------------------------------------------------------------
# The batch survives one bad member
# ----------------------------------------------------------------------
def test_one_failing_member_does_not_discard_the_archive(kb, monkeypatch):
    """The regression: a 2000-file archive whose 41st member could not be saved
    rolled every other document back, so the curator got nothing."""
    db, instance = kb
    from app.services.kb import service, uploads

    real_upsert = service.upsert_candidate
    calls = {"n": 0}

    def flaky(db_, instance_, site_, candidate, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValueError("simulated storage failure")
        return real_upsert(db_, instance_, site_, candidate, **kwargs)

    monkeypatch.setattr(uploads, "upsert_candidate", flaky)

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.md", TEXT)
        archive.writestr("b.md", TEXT + "\n\nSecond report body.\n")
        archive.writestr("c.md", TEXT + "\n\nThird report body.\n")

    result = uploads.import_uploads(db, instance, [("bundle.zip", buffer.getvalue())])

    # Two of three landed, and the failure is named rather than swallowed.
    assert result["imported"] == 2
    assert any("b.md" in p for p in result["problems"])


def test_the_batch_still_records_the_source_when_a_member_fails(kb, monkeypatch):
    """The source is the point of the upload: a partial import must still create
    it, or the curator has nothing to look at."""
    db, instance = kb
    from app.models.sql.kb import KBReferenceSite
    from app.services.kb import service, uploads

    real_upsert = service.upsert_candidate
    monkeypatch.setattr(
        uploads,
        "upsert_candidate",
        lambda *a, **k: (_ for _ in ()).throw(ValueError("simulated")),
    )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.md", TEXT)

    result = uploads.import_uploads(
        db, instance, [("b.zip", buffer.getvalue())], source_name="Partial batch"
    )
    assert result["imported"] == 0
    site = db.get(KBReferenceSite, result["site"]["id"])
    assert site is not None
    assert site.name == "Partial batch"
    assert real_upsert is not None  # keeps the reference meaningful
