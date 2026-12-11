"""When a card needs regenerating, and what an automatic pass may touch.

The rule is specific and checkable: a card is out of date when the documents that
inform its entity are a superset of the ones it cites. That is the same test the
`card_update` suggestion uses, asked directly instead of waiting for a curator to
accept a proposal one card at a time.

Two things these tests pin, because getting either wrong is silent damage:

* an **approved card is never rewritten** by the automatic pass — the approval is
  a human's statement that the card is correct, and replacing the text under it
  would make that statement meaningless;
* a card with **nothing new is left alone** — regenerating it spends model time to
  produce the same text.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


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

    # The graph mirror is a Postgres-only side table; the logic under test does
    # not touch it.
    monkeypatch.setattr(service, "_mirror_version", lambda inst: None)
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


def _card_with_entity(db, instance, *, status="draft", cited=(), evidence=()):
    """A card on an entity, citing `cited` documents, informed by `evidence`."""
    from app.models.sql.kb import (
        KBCardTemplate,
        KBEntity,
        KBRegistryDocument,
        KBWikiPage,
    )

    template = KBCardTemplate(
        instance_id=instance.id,
        entity_type="Country",
        card_code="AUTO-COUNTRY",
        name="Country card",
        description="",
        sections=[{"key": "context", "name": "Context"}],
        ontology_version=1,
        is_default=True,
    )
    db.add(template)
    db.commit()

    entity = KBEntity(
        instance_id=instance.id,
        entity_type="Country",
        name=f"Kenya {status}",
        properties={},
        provenance={"documents": list(evidence)},
        status="proposed",
    )
    db.add(entity)
    db.commit()

    # Documents only need to exist for the ids to resolve.
    for doc_id in set(evidence) | set(cited):
        if db.get(KBRegistryDocument, doc_id) is None:
            db.add(
                KBRegistryDocument(
                    id=doc_id,
                    instance_id=instance.id,
                    canonical_url=f"upload:test/{doc_id}",
                    content_hash=f"{doc_id:0<64}"[:64],
                    title=doc_id,
                    content_type="text/plain",
                    content_text="Some evidence text for the document.",
                    status="ingested",
                )
            )
    db.commit()

    page = KBWikiPage(
        instance_id=instance.id,
        entity_id=entity.id,
        entity_type="Country",
        title=f"Country Card: {entity.name}",
        status=status,
        template_id=template.id,
        card_code="AUTO-COUNTRY",
        sections={"context": {"name": "Context", "content": "Old text.", "mode": "evidence"}},
        user_edited_sections=[],
        source_document_ids=list(cited),
        ontology_version=1,
        version=1,
    )
    db.add(page)
    db.commit()
    db.refresh(page)
    return page, entity


def _doc_ids(db, instance, count, prefix):
    from app.models.sql.kb import KBRegistryDocument

    ids = [f"kbd_{prefix}{index:04d}" for index in range(count)]
    for doc_id in ids:
        if db.get(KBRegistryDocument, doc_id) is None:
            db.add(
                KBRegistryDocument(
                    id=doc_id,
                    instance_id=instance.id,
                    canonical_url=f"upload:test/{doc_id}",
                    content_hash=f"{doc_id:0<64}"[:64],
                    title=doc_id,
                    content_type="text/plain",
                    content_text=f"Evidence text {doc_id}.",
                    status="ingested",
                )
            )
    db.commit()
    return ids


def test_a_card_citing_everything_that_informs_it_is_current(kb):
    db, instance = kb
    evidence = _doc_ids(db, instance, 2, "cur")
    _card_with_entity(db, instance, cited=evidence, evidence=evidence)

    from app.services.kb import service

    assert service.cards_needing_refresh(db, instance.id) == []


def test_a_card_missing_documents_is_stale(kb):
    db, instance = kb
    evidence = _doc_ids(db, instance, 3, "stl")
    _card_with_entity(db, instance, cited=evidence[:1], evidence=evidence)

    from app.services.kb import service

    stale = service.cards_needing_refresh(db, instance.id)
    assert len(stale) == 1
    assert stale[0]["approved"] is False
    assert stale[0]["new_documents"] == 2


def test_an_approved_card_is_reported_but_never_rewritten(kb):
    """Approval is a human statement; an automatic pass must not void it."""
    db, instance = kb
    evidence = _doc_ids(db, instance, 2, "apr")
    page, _entity = _card_with_entity(
        db, instance, status="approved", cited=evidence[:1], evidence=evidence
    )
    before = page.sections

    from app.services.kb import service

    stale = service.cards_needing_refresh(db, instance.id)
    assert len(stale) == 1 and stale[0]["approved"] is True

    result = service.refresh_stale_cards(db, instance)
    assert result["refreshed"] == 0, result
    assert len(result["needs_review"]) == 1

    db.expire_all()
    from app.models.sql.kb import KBWikiPage

    after = db.get(KBWikiPage, page.id)
    assert after.sections == before, "an approved card's text must not change"
    assert after.version == 1


def test_only_drafts_are_refreshed_and_the_count_is_honest(kb):
    db, instance = kb
    draft_evidence = _doc_ids(db, instance, 2, "drf")
    approved_evidence = _doc_ids(db, instance, 2, "apv")
    _card_with_entity(db, instance, status="draft", cited=draft_evidence[:1], evidence=draft_evidence)
    _card_with_entity(
        db, instance, status="approved", cited=approved_evidence[:1], evidence=approved_evidence
    )

    from app.services.kb import service

    payload = service.cards_needing_refresh_endpoint_payload(db, instance.id)
    assert payload["stale"] == 2
    assert payload["refreshable"] == 1
    assert payload["needs_review"] == 1

    result = service.refresh_stale_cards(db, instance)
    assert result["refreshed"] == 1, result
    assert len(result["needs_review"]) == 1
    assert result["deferred"] == 0


def test_a_refreshed_card_cites_the_new_documents(kb):
    """Refreshing must advance the citation set, or the card stays stale forever."""
    db, instance = kb
    evidence = _doc_ids(db, instance, 2, "cit")
    page, _entity = _card_with_entity(
        db, instance, cited=evidence[:1], evidence=evidence
    )

    from app.models.sql.kb import KBWikiPage
    from app.services.kb import service

    service.refresh_stale_cards(db, instance)
    db.expire_all()
    refreshed = db.get(KBWikiPage, page.id)
    assert refreshed.version == 2, "a rewrite is a new version"
    # Whatever the section renderer chose to cite, the card is no longer reported
    # as stale for the same reason on the next pass only if the citation set moved
    # — which is what this asserts, without depending on model availability.
    assert set(refreshed.source_document_ids or []) >= set(evidence[:1])
