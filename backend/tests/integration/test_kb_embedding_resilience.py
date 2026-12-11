"""Regressions for the batch-ingest failure of 2026-12-11.

A curator uploaded a batch and every Office document failed with

    PendingRollbackError: This Session's transaction has been rolled back due to
    a previous exception during flush ... Original exception was:
    (psycopg2.errors.InFailedSqlTransaction) current transaction is aborted

The PendingRollbackError was the third link in a chain, and only the first link
was a real data problem:

1. ``document_embeddings.document_type`` was ``VARCHAR(50)`` and held the
   document's MIME type. The Office Open XML types are longer than that --
   ``application/vnd.openxmlformats-officedocument.wordprocessingml.document`` is
   71 characters -- so the very first chunk of every DOCX and XLSX failed with
   ``value too long for type character varying(50)``. Every other chunk then
   failed for a different reason, because the first failure had aborted the
   transaction.
2. The embedding call swallowed that exception but did not roll anything back, so
   the session stayed poisoned. The chunk-row flush then failed, and the caller
   saw a ``PendingRollbackError`` and lost an otherwise good document -- chunks,
   graph facts and all.
3. Separately, a duplicate content hash reached ``upsert_candidate``'s INSERT
   without being recognised, surfacing as ``IntegrityError`` ("could not be
   saved") instead of "this document is already registered".

``tests/integration`` because all three are properties of a real PostgreSQL:
column widths, transaction behaviour and a unique constraint. Skipped when
``KB_TEST_DATABASE_URL`` is unset.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture(scope="module")
def instance_env():
    """A provisioned KB instance in a scratch database, torn down afterwards."""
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
    name = f"Embedding width test {uuid.uuid4().hex[:8]}"
    instance = provisioning.create_instance(name, "integration test instance")
    yield instance, instance_session
    try:
        provisioning.delete_instance(instance.id, hard=True)
    except Exception:
        pass


def test_the_office_mime_types_fit_the_embedding_columns(instance_env):
    """The column that broke the batch accepts a real DOCX and XLSX MIME type.

    Asserted against the live catalogue rather than against a constant, because
    the defect was a column width and a constant would have said 50 was fine.
    """
    instance, instance_session = instance_env
    from sqlalchemy import text

    from app.services.kb import vectors

    assert len(DOCX_MIME) > 50 and len(XLSX_MIME) > 50, (
        "these constants exist to be longer than the old VARCHAR(50)"
    )

    with instance_session(instance.id) as (local, db):
        widths = dict(
            db.execute(
                text(
                    """
                    SELECT column_name, character_maximum_length
                    FROM information_schema.columns
                    WHERE table_name = 'document_embeddings'
                      AND column_name IN ('document_type', 'document_source')
                    """
                )
            ).fetchall()
        )
        assert widths["document_type"] >= len(DOCX_MIME), widths
        assert widths["document_type"] >= len(XLSX_MIME), widths
        # A canonical URL may reach 1000 in the registry; the copy here must not
        # be the narrower of the two.
        assert widths["document_source"] >= 1000, widths


def test_a_docx_chunk_can_be_stored(instance_env):
    """The exact call that failed: a chunk from a DOCX, with a long source URL."""
    instance, instance_session = instance_env
    from app.services.kb import vectors

    with instance_session(instance.id) as (local, db):
        status = vectors.store_embedding(
            db,
            document_id=f"{local.id}:kbd_probe:0",
            content="A chunk of a Word document.",
            document_type=DOCX_MIME,
            document_source="upload:shape/" + ("d" * 600) + ".docx",
            vector=[0.01] * vectors.dimensions(),
            metadata={"probe": True},
        )
        db.commit()
        assert status == "embedded"


def test_a_failed_embedding_does_not_cost_the_document(instance_env, monkeypatch):
    """One chunk that cannot embed must not roll back the whole ingestion.

    Before the savepoint, the failing INSERT aborted the transaction and the
    exception was swallowed, so every later statement -- including the flush of
    the chunk rows -- failed with ``current transaction is aborted`` and the
    document was lost.
    """
    instance, instance_session = instance_env
    from sqlalchemy import text

    from app.models.sql.kb import KBChunk, KBRegistryDocument
    from app.services.kb import service, vectors

    real_store = vectors.store_embedding
    calls = {"n": 0}

    def flaky_store(db, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            # A real database error, not a Python one: this is what poisons a
            # transaction. Division by zero is the cheapest statement that
            # aborts it, and it fails at the same layer the over-long value did.
            db.execute(text("SELECT 1/0"))
        return real_store(db, **kwargs)

    monkeypatch.setattr(vectors, "store_embedding", flaky_store)

    with instance_session(instance.id) as (local, db):
        doc = service.upsert_candidate(
            db,
            local,
            None,
            {
                "title": "A long Word document",
                "canonical_url": "upload:shape/long.docx",
                "content_type": DOCX_MIME,
                # Long enough to produce several chunks, so a first-chunk failure
                # cannot pass by there being only one chunk.
                "content_text": ("Flood preparedness guidance. " * 400),
                "status": "validated",
            },
            actor="test",
        )
        document_id = doc.id
        db.commit()

        outcome = service.ingest_and_index_document(
            db, local, document_id, actor="test"
        )
        assert outcome["ingestion"]["status"] == "ingested"
        assert calls["n"] > 1, "the test must have attempted more than one chunk"

        db.expire_all()
        document = db.get(KBRegistryDocument, document_id)
        assert document.status == "ingested"
        chunks = db.query(KBChunk).filter(KBChunk.document_id == document_id).all()
        assert chunks, "the chunk rows must be persisted despite the failed embedding"
        assert any(c.embedding_status == "failed" for c in chunks), [
            c.embedding_status for c in chunks
        ]
        # The failure is recorded on the document, so a degraded ingestion is
        # diagnosable without the service log.
        assert (document.crawl_metadata or {}).get("embedding_errors")


def test_a_duplicate_content_hash_resolves_to_the_existing_document(
    instance_env, monkeypatch
):
    """A constraint violation on the content hash must not fail the save.

    The second call's up-front lookup is forced to miss, which is what a
    concurrent writer (or a second member of the same archive) produces: the
    duplicate check passes and the INSERT then collides with the unique index.
    Before the fix that collision reached the caller as ``IntegrityError`` and the
    uploader reported "could not be saved", silently dropping a document it
    already held.
    """
    instance, instance_session = instance_env
    from app.models.sql.kb import KBRegistryDocument
    from app.services.kb import service

    payload = {
        "title": "Bridging the Divide",
        "canonical_url": "upload:shape/Bridging-the-Divide.pdf",
        "content_type": "application/pdf",
        "content_text": "A report about conflict and disaster displacement. " * 20,
        "status": "validated",
    }

    real_find = service._find_by_content_hash
    calls = {"n": 0}

    def racing_find(db, instance_id, digest):
        calls["n"] += 1
        if calls["n"] == 2:
            return None  # simulate losing the race to another writer
        return real_find(db, instance_id, digest)

    monkeypatch.setattr(service, "_find_by_content_hash", racing_find)

    with instance_session(instance.id) as (local, db):
        first = service.upsert_candidate(db, local, None, payload, actor="test")
        db.commit()
        first_id = first.id

        # Must not raise.
        second = service.upsert_candidate(db, local, None, payload, actor="test")
        db.commit()
        assert second.id == first_id
        assert calls["n"] >= 3, "the constraint path must have been exercised"

        rows = (
            db.query(KBRegistryDocument)
            .filter(KBRegistryDocument.content_hash == first.content_hash)
            .all()
        )
        assert len(rows) == 1, "the same bytes must never be two documents"


def test_one_bad_document_does_not_fail_the_batch(instance_env, monkeypatch):
    """A batch must survive one document that cannot be ingested.

    Reproduces the job-level failure: an exception escapes ``ingest_document``
    leaving the transaction aborted, and the batch handler then writes the failure
    to the same session. Before the fix that write raised PendingRollbackError and
    the whole batch died -- the user's "tried to ingest a document batch" error.
    """
    instance, instance_session = instance_env
    from sqlalchemy import text

    from app.models.sql.kb import KBChunk, KBRegistryDocument
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        good = service.upsert_candidate(
            db,
            local,
            None,
            {
                "title": "A document that ingests",
                "canonical_url": "upload:shape/good.text",
                "content_type": "text/plain",
                "content_text": "This document ingests normally. " * 40,
                "status": "validated",
            },
            actor="test",
        )
        bad = service.upsert_candidate(
            db,
            local,
            None,
            {
                "title": "A document that cannot",
                "canonical_url": "upload:shape/bad.docx",
                "content_type": DOCX_MIME,
                "content_text": "This document will fail to ingest. " * 40,
                "status": "validated",
            },
            actor="test",
        )
        db.commit()
        good_id, bad_id = good.id, bad.id

        real_ingest = service.ingest_document

        def poisoned(db, instance, doc, **kwargs):
            if doc.id == bad_id:
                # A real database error that escapes the per-document handlers,
                # leaving the transaction aborted -- what the DOCX MIME overflow
                # did before the embedding savepoint existed.
                db.execute(text("SELECT 1/0"))
            return real_ingest(db, instance, doc, **kwargs)

        monkeypatch.setattr(service, "ingest_document", poisoned)

        # Must not raise.
        outcome = service.ingest_validated(db, local, actor="test")

        db.expire_all()
        by_id = {r["document_id"]: r for r in outcome["results"]}
        assert by_id[bad_id]["status"] == "failed", by_id[bad_id]
        assert by_id[good_id]["status"] == "ingested", by_id[good_id]
        assert outcome["ingested"] >= 1

        good_doc = db.get(KBRegistryDocument, good_id)
        bad_doc = db.get(KBRegistryDocument, bad_id)
        assert good_doc.status == "ingested"
        assert db.query(KBChunk).filter(KBChunk.document_id == good_id).count() > 0
        assert bad_doc.status == "failed"
        assert (bad_doc.crawl_metadata or {}).get("error")
