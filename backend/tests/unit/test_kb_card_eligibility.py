"""The gate between the graph and the card factory, and the card lifecycle.

The graph is built for recall: a node that is wrong is visible, mergeable and
cheap. A card is a claim published to a reader, and a wrong one costs trust.
This file pins the line between the two:

* an entity only gets a card proposal when its name fits its type and it has
  facts from more than one document;
* a deletion is remembered, so the same card is not proposed on the next run;
* deleting a card keeps the knowledge the card was built from;
* every card can be rewritten in one operation, and an approval is not silently
  overwritten.
"""

from __future__ import annotations

from datetime import datetime, timezone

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

    monkeypatch.setattr(service, "_mirror_version", lambda inst: None)
    # The ontology is the authority for which names fit which type; a small
    # explicit vocabulary keeps these tests about the gate, not about parsing.
    monkeypatch.setattr(
        service,
        "ontology_document",
        lambda db, instance_id: {
            "entity_types": [
                {"name": "Country", "label": "Country", "properties": []},
                {"name": "Settlement", "label": "Settlement", "properties": []},
                {"name": "Person", "label": "Person", "properties": []},
            ],
            "relationships": [],
            "concept_schemes": [],
        },
    )
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


def _entity(db, instance, name, entity_type, *, documents, with_property=True):
    from app.models.sql.kb import KBEntity

    properties = {}
    if with_property:
        properties["populationFigure"] = [
            {
                "value": 285000,
                "date": "2025-01-15",
                "source_document_id": documents[0] if documents else None,
            }
        ]
    entity = KBEntity(
        instance_id=instance.id,
        entity_type=entity_type,
        name=name,
        properties=properties,
        provenance={"documents": list(documents), "sources": [], "orphaned_documents": []},
        confidence=0.9,
    )
    db.add(entity)
    db.commit()
    db.refresh(entity)
    return entity


def _template(db, instance, *, entity_type="Country", card_code="KC-2", eligibility=None):
    from app.models.sql.kb import KBCardTemplate

    row = KBCardTemplate(
        instance_id=instance.id,
        entity_type=entity_type,
        card_code=card_code,
        name=f"{entity_type} card",
        description="",
        sections=[{"key": "overview", "name": "Overview"}],
        eligibility=eligibility or {},
        ontology_version=1,
        is_default=True,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _page(db, instance, entity, *, status="draft", template=None):
    from app.models.sql.kb import KBWikiPage

    page = KBWikiPage(
        instance_id=instance.id,
        entity_id=entity.id,
        entity_type=entity.entity_type,
        title=f"{entity.entity_type} card: {entity.name}",
        status=status,
        template_id=template.id if template else None,
        card_code=template.card_code if template else None,
        sections={"overview": {"content": "Old text.", "mode": "narrative"}},
        user_edited_sections=[],
        source_document_ids=["kbd_1"],
        ontology_version=1,
        version=1,
    )
    db.add(page)
    db.commit()
    db.refresh(page)
    return page


# ----------------------------------------------------------------------
# The admission gate
# ----------------------------------------------------------------------
def test_a_name_that_does_not_fit_its_type_cannot_carry_a_card(kb):
    from app.services.kb import eligibility

    db, instance = kb
    entity = _entity(
        db, instance, "Marco Rubio", "Settlement", documents=["kbd_1", "kbd_2"]
    )
    verdict = eligibility.evaluate(db, instance.id, entity)
    assert not verdict.ok
    assert "does not fit" in verdict.reasons[0]


def test_one_document_is_not_a_corpus(kb):
    from app.services.kb import eligibility

    db, instance = kb
    entity = _entity(db, instance, "Kenya", "Country", documents=["kbd_1"])
    verdict = eligibility.evaluate(db, instance.id, entity)
    assert not verdict.ok
    assert any("document" in reason for reason in verdict.reasons)


def test_an_entity_with_no_facts_is_a_mention_not_a_concept(kb):
    from app.services.kb import eligibility

    db, instance = kb
    entity = _entity(
        db, instance, "Kenya", "Country", documents=["kbd_1", "kbd_2"], with_property=False
    )
    verdict = eligibility.evaluate(db, instance.id, entity)
    assert not verdict.ok


def test_a_supported_entity_clears_the_gate(kb):
    from app.services.kb import eligibility

    db, instance = kb
    entity = _entity(db, instance, "Kenya", "Country", documents=["kbd_1", "kbd_2"])
    verdict = eligibility.evaluate(db, instance.id, entity)
    assert verdict.ok, verdict.reasons
    assert verdict.signals["documents"] == 2


def test_a_template_can_require_its_own_evidence(kb):
    """A card about an intervention needs an intervention, not just a node."""
    from app.services.kb import eligibility

    db, instance = kb
    template = _template(
        db,
        instance,
        entity_type="Country",
        eligibility={"required_any_properties": ["iso3"]},
    )
    entity = _entity(db, instance, "Kenya", "Country", documents=["kbd_1", "kbd_2"])
    verdict = eligibility.evaluate(db, instance.id, entity, template)
    assert not verdict.ok
    assert any("iso3" in reason for reason in verdict.reasons)


def test_the_evidence_score_never_reaches_the_auto_accept_threshold(kb):
    from app.services.kb import eligibility

    best = eligibility.suggestion_confidence(
        {"properties": 10, "relationships": 40, "documents": 200, "entity_confidence": 0.99}
    )
    assert best < 0.9, "a new card is a curator's decision, never an automatic one"


# ----------------------------------------------------------------------
# Suggestions
# ----------------------------------------------------------------------
def test_suggestions_are_withheld_and_the_reason_is_recorded(kb):
    """One summary, not one audit row per refused entity.

    The reason a queue is empty is worth recording once. A row per withheld
    entity put 1,600 rows into an audit table meant to be read, and said
    nothing a single grouped count does not.
    """
    from app.models.sql.kb import KBAuditEvent
    from app.services.kb import service

    db, instance = kb
    _template(db, instance, entity_type="Settlement", card_code="AUTO-SETTLEMENT")
    _entity(db, instance, "Marco Rubio", "Settlement", documents=["kbd_1", "kbd_2"])

    created = service.generate_suggestions(db, instance)
    assert created == []
    events = [row for row in db.query(KBAuditEvent).all()]
    types = {row.event_type for row in events}
    assert "suggestions_withheld_summary" in types
    assert "suggestion_withheld" not in types, "the per-entity rows were the spam"
    summary = next(row for row in events if row.event_type == "suggestions_withheld_summary")
    assert summary.detail.get("reasons"), "the summary must say why, not only how many"


def test_a_dismissed_card_is_not_proposed_again(kb):
    """A dismissal is a decision. Re-proposing it made the queue re-litigate it."""
    from app.models.sql.kb import KBSuggestion
    from app.services.kb import service

    db, instance = kb
    _template(db, instance, entity_type="Country", card_code="KC-2")
    entity = _entity(db, instance, "Kenya", "Country", documents=["kbd_1", "kbd_2"])
    db.add(
        KBSuggestion(
            instance_id=instance.id,
            suggestion_type="new_card",
            entity_type="Country",
            title="Create KC-2 card for Kenya",
            status="dismissed",
            confidence=0.6,
            payload={"entity_id": entity.id},
            entity_id=entity.id,
        )
    )
    db.commit()

    created = service.generate_suggestions(db, instance)
    assert created == []


def test_auto_accept_does_not_create_cards(kb):
    """It applied 59 unreviewed cards in a real instance; creating is a decision."""
    from app.models.sql.kb import KBSuggestion
    from app.services.kb import service

    db, instance = kb
    entity = _entity(db, instance, "Kenya", "Country", documents=["kbd_1", "kbd_2"])
    db.add(
        KBSuggestion(
            instance_id=instance.id,
            suggestion_type="new_card",
            entity_type="Country",
            title="Create KC-2 card for Kenya",
            status="pending",
            confidence=0.99,
            payload={"entity_id": entity.id},
            entity_id=entity.id,
        )
    )
    db.commit()

    result = service.auto_accept(db, instance, actor="test")
    assert result["accepted"] == []
    assert service.list_pages(db, instance.id) == []


# ----------------------------------------------------------------------
# Card lifecycle
# ----------------------------------------------------------------------
def test_deleting_a_card_keeps_the_entity_and_its_facts(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    entity = _entity(db, instance, "Kenya", "Country", documents=["kbd_1", "kbd_2"])
    page = _page(db, instance, entity)

    service.delete_page(db, instance, page.id, actor="test")

    assert service.list_pages(db, instance.id) == []
    survivor = db.get(KBEntity, entity.id)
    assert survivor is not None, "the knowledge must outlive the view"
    assert survivor.properties["populationFigure"]


def test_deleting_a_card_withholds_it_from_the_next_suggestion_run(kb):
    """Otherwise the engine recreates what a curator just deleted."""
    from app.services.kb import service

    db, instance = kb
    template = _template(db, instance, entity_type="Country", card_code="KC-2")
    entity = _entity(db, instance, "Kenya", "Country", documents=["kbd_1", "kbd_2"])
    page = _page(db, instance, entity, template=template)

    service.delete_page(db, instance, page.id, actor="test")
    created = service.generate_suggestions(db, instance)
    assert created == []


def test_a_bulk_delete_reports_missing_ids_and_deletes_the_rest(kb):
    from app.services.kb import service

    db, instance = kb
    first = _page(db, instance, _entity(db, instance, "Kenya", "Country", documents=["a", "b"]))
    second = _page(db, instance, _entity(db, instance, "Uganda", "Country", documents=["a", "b"]))

    result = service.delete_pages(
        db, instance, [first.id, second.id, "kbp_missing"], actor="test"
    )
    assert result["deleted"] == 2
    assert result["missing"] == ["kbp_missing"]
    assert service.list_pages(db, instance.id) == []


def test_regenerate_all_skips_approved_cards_unless_asked(kb, monkeypatch):
    from app.services.kb import service

    db, instance = kb
    draft_entity = _entity(db, instance, "Kenya", "Country", documents=["a", "b"])
    approved_entity = _entity(db, instance, "Uganda", "Country", documents=["a", "b"])
    draft = _page(db, instance, draft_entity, status="draft")
    approved = _page(db, instance, approved_entity, status="approved")

    rewritten = []
    monkeypatch.setattr(
        service,
        "regenerate_page",
        lambda db, instance, page_id, **kw: rewritten.append(page_id) or {"report": [{"key": "overview"}]},
    )

    result = service.regenerate_all_cards(db, instance, actor="test")
    assert rewritten == [draft.id]
    assert result["skipped_approved"] == 1

    result = service.regenerate_all_cards(db, instance, actor="test", include_approved=True)
    assert set(rewritten) == {draft.id, approved.id}
    assert result["skipped_approved"] == 0


def test_one_failing_card_does_not_stop_the_run(kb, monkeypatch):
    from app.services.kb import service

    db, instance = kb
    broken = _page(db, instance, _entity(db, instance, "Kenya", "Country", documents=["a", "b"]))
    healthy = _page(db, instance, _entity(db, instance, "Uganda", "Country", documents=["a", "b"]))

    def fake_regenerate(db, instance, page_id, **kw):
        if page_id == broken.id:
            raise ValueError("this card is not attached to a graph entity")
        return {"report": [{"key": "overview"}]}

    monkeypatch.setattr(service, "regenerate_page", fake_regenerate)

    result = service.regenerate_all_cards(db, instance, actor="test")
    assert result["failed"] == 1
    assert result["regenerated"] == 1
    assert {row["page_id"] for row in result["results"]} == {broken.id, healthy.id}


def test_a_card_deleted_mid_run_is_skipped_not_a_failure(kb, monkeypatch):
    """A run over a large corpus takes minutes; a curator may delete as it goes.

    Regression from a live run: the job held ORM instances loaded at the start,
    wrote a revision for a page that had just been deleted, and the failed flush
    left the session rollback-only — so the *next* card failed too and the whole
    job reported "failed" with a foreign-key violation nobody could act on.
    """
    from app.services.kb import service

    db, instance = kb
    first = _page(db, instance, _entity(db, instance, "Kenya", "Country", documents=["a", "b"]))
    second = _page(db, instance, _entity(db, instance, "Uganda", "Country", documents=["a", "b"]))

    called = []

    def fake_regenerate(db, instance, page_id, **kw):
        called.append(page_id)
        # Simulate the card disappearing between being listed and being reached.
        if page_id == first.id:
            db.query(type(first)).filter(type(first).id == page_id).delete()
            db.commit()
            raise ValueError("Page not found")
        return {"report": [{"key": "overview"}]}

    monkeypatch.setattr(service, "regenerate_page", fake_regenerate)

    result = service.regenerate_all_cards(db, instance, actor="test")
    assert result["failed"] == 0, "a card someone deleted is not a failure"
    assert result["deleted"] == 1
    assert result["regenerated"] == 1, "the surviving card must still be rewritten"
    assert {row["page_id"] for row in result["results"]} == {first.id, second.id}


def test_a_deleted_card_is_reported_as_deleted_not_failed(kb, monkeypatch):
    from app.services.kb import service

    db, instance = kb
    doomed = _page(db, instance, _entity(db, instance, "Kenya", "Country", documents=["a", "b"]))
    # The survivor exists so the run has a card left to rewrite after the other
    # one disappears; its identity is not asserted here.
    _page(db, instance, _entity(db, instance, "Uganda", "Country", documents=["a", "b"]))

    def fake_regenerate(db, instance, page_id, **kw):
        return {"report": [{"key": "overview"}]}

    monkeypatch.setattr(service, "regenerate_page", fake_regenerate)
    # Gone before the run starts: the run lists ids, then finds the row missing.
    service.delete_pages(db, instance, [doomed.id], actor="test", remember=False)

    result = service.regenerate_all_cards(db, instance, actor="test")
    assert result["regenerated"] == 1
    assert result["failed"] == 0


def test_a_card_deleted_while_it_is_being_written_counts_as_deleted(kb, monkeypatch):
    """The exact live failure: the row was visible when reached, gone when written.

    `regenerate_page` got as far as inserting a revision, PostgreSQL rejected the
    foreign key because the page had just been deleted, and the run reported a
    failure a curator could do nothing about. It is a deletion.
    """
    from app.services.kb import service

    db, instance = kb
    page = _page(db, instance, _entity(db, instance, "Kenya", "Country", documents=["a", "b"]))
    page_id = page.id

    def fake_regenerate(db, instance, page_id_arg, **kw):
        service.delete_pages(db, instance, [page_id], actor="test", remember=False)
        raise RuntimeError("insert or update on table violates foreign key constraint")

    monkeypatch.setattr(service, "regenerate_page", fake_regenerate)

    result = service.regenerate_all_cards(db, instance, actor="test")
    assert result["failed"] == 0
    assert result["deleted"] == 1
    assert result["regenerated"] == 0


def test_a_refinement_is_only_proposed_for_a_concrete_type(kb, monkeypatch):
    """A label with no type context is not an ontology change anyone can judge.

    The queue filled with "add 'Reviewer Comments' to every Entity" — a column
    read under a type, proposed against the abstract root. A proposal must name
    the type the evidence came from, or not be made.
    """
    from app.models.sql.kb import KBUnmappedSignal
    from app.services.kb import service

    db, instance = kb
    db.add(
        KBUnmappedSignal(
            instance_id=instance.id,
            kind="property",
            label="Voter Turnout",
            entity_type="Country",
            occurrences=6,
        )
    )
    db.add(
        KBUnmappedSignal(
            instance_id=instance.id,
            kind="property",
            label="Reviewer Comments",
            entity_type=None,
            occurrences=6,
        )
    )
    db.commit()

    created = service.generate_suggestions(db, instance)
    titles = [item["title"] for item in created if item["type"] == "ontology_refinement"]
    assert any("Voter Turnout" in title for title in titles)
    assert not any("Reviewer Comments" in title for title in titles)


def test_a_name_only_entity_needs_wide_attestation_for_a_card(kb):
    """Recording a name and writing a card about it are different bars.

    Five documents make a name worth storing; only very wide attestation makes a
    card worth a curator's time, because a name-only entity has no facts to write
    from and the card would be ten coverage gaps.
    """
    from app.models.sql.kb import KBEntity
    from app.services.kb import eligibility

    db, instance = kb
    five = KBEntity(
        instance_id=instance.id,
        entity_type="Country",
        name="Kenya",
        properties={},
        provenance={"documents": [f"d{i}" for i in range(5)]},
        confidence=0.6,
        status="proposed",
    )
    db.add(five)
    db.commit()
    db.refresh(five)

    verdict = eligibility.evaluate(db, instance.id, five)
    assert not verdict.ok
    assert str(eligibility.CARD_MIN_MENTION_DOCUMENTS) in verdict.reasons[0]


def test_wide_attestation_clears_the_card_floor(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import eligibility

    db, instance = kb
    wide = KBEntity(
        instance_id=instance.id,
        entity_type="Country",
        name="Kenya",
        properties={},
        provenance={"documents": [f"d{i}" for i in range(60)]},
        confidence=0.6,
        status="proposed",
    )
    db.add(wide)
    db.commit()
    db.refresh(wide)

    assert eligibility.evaluate(db, instance.id, wide).ok
