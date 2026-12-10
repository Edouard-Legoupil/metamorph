"""Human section labels: corrected once, honoured after re-ingestion.

The failure this prevents is quiet. A curator relabels a "Findings" chunk that the
rules called *methodology*; the document is re-ingested unchanged, new chunk rows
are created, and the label silently reverts — so the mapping run skips the very
evidence the curator fixed.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services.kb import corrections


@pytest.fixture()
def kb(tmp_path):
    from app.models.sql.kb import KBBase, KBInstance

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="Test KB", slug="test-kb", database_name="test_kb")
    db.add(instance)
    db.commit()
    db.refresh(instance)
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


TEXT = (
    "Coverage rose in 2024 by twelve percent across the region. Households "
    "reported better access to services than in the previous year."
)


def _document_with_chunk(db, instance, content_hash="hash-1"):
    from app.models.sql.kb import KBChunk, KBRegistryDocument

    document = KBRegistryDocument(
        instance_id=instance.id,
        canonical_url="https://example.org/report",
        content_hash=content_hash,
        title="Report",
        content_text=TEXT,
        status="ingested",
    )
    db.add(document)
    db.commit()
    db.refresh(document)
    chunk = KBChunk(
        instance_id=instance.id,
        document_id=document.id,
        chunk_index=0,
        content=TEXT,
        section_type="methodology",
        section_type_source="rules",
    )
    db.add(chunk)
    db.commit()
    db.refresh(chunk)
    return document, chunk


def test_a_correction_updates_the_chunk_and_records_its_provenance(kb):
    from app.models.sql.kb import KBAuditEvent, KBChunkCorrection

    db, instance = kb
    document, chunk = _document_with_chunk(db, instance)

    result = corrections.set_section_type(
        db, instance.id, document.id, chunk.id, "findings", actor="curator@example.org"
    )

    db.refresh(chunk)
    assert chunk.section_type == "findings"
    assert chunk.section_type_source == "human"
    assert result["correction"]["previous_type"] == "methodology"
    assert result["correction"]["corrected_by"] == "curator@example.org"

    stored = db.query(KBChunkCorrection).one()
    assert stored.content_hash == document.content_hash

    audit = db.query(KBAuditEvent).one()
    assert audit.event_type == "chunk_section_corrected"
    assert audit.detail["previous_type"] == "methodology"
    assert audit.detail["section_type"] == "findings"
    assert audit.actor == "curator@example.org"


def test_an_unknown_label_is_refused(kb):
    db, instance = kb
    document, chunk = _document_with_chunk(db, instance)
    with pytest.raises(ValueError, match="section_type must be one of"):
        corrections.set_section_type(db, instance.id, document.id, chunk.id, "awesome")


def test_a_chunk_from_another_document_is_refused(kb):
    db, instance = kb
    document, chunk = _document_with_chunk(db, instance)
    other, _ = _document_with_chunk(db, instance, content_hash="hash-2")
    with pytest.raises(KeyError, match="chunk not found"):
        corrections.set_section_type(db, instance.id, other.id, chunk.id, "findings")


def test_a_missing_document_is_refused(kb):
    db, instance = kb
    _document, chunk = _document_with_chunk(db, instance)
    with pytest.raises(KeyError, match="document not found"):
        corrections.set_section_type(db, instance.id, "missing", chunk.id, "findings")


def test_the_correction_survives_reingestion_of_unchanged_content(kb):
    from app.models.sql.kb import KBChunk

    db, instance = kb
    document, chunk = _document_with_chunk(db, instance)
    corrections.set_section_type(db, instance.id, document.id, chunk.id, "findings")

    # Re-ingest: the old rows go, new rows arrive with fresh inferred labels.
    db.delete(chunk)
    db.commit()
    fresh = KBChunk(
        instance_id=instance.id,
        document_id=document.id,
        chunk_index=0,
        content=TEXT,
        section_type="methodology",
        section_type_source="rules",
    )
    db.add(fresh)
    db.commit()

    summary = corrections.apply_corrections(db, instance.id, document, [fresh])
    db.commit()

    db.refresh(fresh)
    assert summary["applied"] == 1
    assert summary["by_section"] == {"findings": 1}
    assert fresh.section_type == "findings"
    assert fresh.section_type_source == "human"


def test_a_correction_does_not_follow_changed_content(kb):
    from app.models.sql.kb import KBChunk

    db, instance = kb
    document, chunk = _document_with_chunk(db, instance)
    corrections.set_section_type(db, instance.id, document.id, chunk.id, "findings")

    # The document changed: same id, new content hash, and the chunk row is
    # replaced the way re-ingestion replaces it.
    document.content_hash = "hash-2"
    db.delete(chunk)
    db.commit()
    fresh = KBChunk(
        instance_id=instance.id,
        document_id=document.id,
        chunk_index=0,
        content="Different text entirely.",
        section_type="other",
        section_type_source="rules",
    )
    db.add(fresh)
    db.commit()

    summary = corrections.apply_corrections(db, instance.id, document, [fresh])
    db.commit()

    db.refresh(fresh)
    assert summary["applied"] == 0
    assert fresh.section_type == "other", "a label must not attach to text it never described"


def test_corrections_are_listed_for_a_document(kb):
    db, instance = kb
    document, chunk = _document_with_chunk(db, instance)
    corrections.set_section_type(db, instance.id, document.id, chunk.id, "findings")
    rows = corrections.list_corrections(db, instance.id, document.id)
    assert len(rows) == 1
    assert rows[0]["section_type"] == "findings"
