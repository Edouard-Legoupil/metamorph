"""When two sources disagree, and when they do not.

Contradiction detection used to fire only while indexing a new fact, and only
when both facts carried the *same* non-null date. On a real corpus every fact
was undated, so nothing was ever raised — the queue said the knowledge base
agreed with itself when the truth was that nothing had been compared.

These tests pin the re-scan rule:

* two documents, one property, different values, same date → a contradiction;
* two documents, different values, no dates → a contradiction, labelled as
  uncertain rather than as certain;
* different dates → change over time, not a contradiction;
* one document → the extractor disagreeing with itself, not the corpus;
* a property the corpus uses as a set → not a contradiction;
* re-scanning does not re-litigate a pair a curator already saw, but a third
  value is a new question.

SQLite-backed: these assert a rule, not a migration.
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

    monkeypatch.setattr(service, "_mirror_version", lambda inst: None)
    monkeypatch.setattr(
        service,
        "ontology_document",
        lambda db, instance_id: {
            "entity_types": [
                {"name": "Settlement", "label": "Settlement", "properties": []},
                {"name": "Activity", "label": "Activity", "properties": []},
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


def _fact(value, *, document_id, date=None, title=None):
    return {
        "value": value,
        "datatype": "string",
        "date": date,
        "source_document_id": document_id,
        "source_title": title or document_id,
        "source_url": f"https://example.org/{document_id}",
        "confidence": 0.8,
        "stale": False,
        "orphaned": False,
    }


def _entity(db, instance, name, entity_type, properties):
    from app.models.sql.kb import KBEntity

    row = KBEntity(
        instance_id=instance.id,
        entity_type=entity_type,
        name=name,
        properties=properties,
        provenance={"documents": []},
        status="proposed",
    )
    db.add(row)
    db.commit()
    return row


def test_same_date_disagreement_is_a_contradiction(kb):
    db, instance = kb
    from app.services.kb import service

    _entity(
        db,
        instance,
        "Kakuma",
        "Settlement",
        {
            "populationFigure": [
                _fact("285000", document_id="kbd_a", date="2025-01-15"),
                _fact("310000", document_id="kbd_b", date="2025-01-15"),
            ]
        },
    )

    candidates, suppressed = service.find_fact_contradictions(db, instance)

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate["property"] == "populationFigure"
    assert candidate["basis"] == "same_date"
    assert candidate["confidence"] == pytest.approx(0.95)
    assert suppressed["multi_valued"] == 0


def test_undated_disagreement_is_raised_but_labelled_uncertain(kb):
    db, instance = kb
    from app.services.kb import service

    # The shape every fact in the live corpus has: a value and no date.
    _entity(
        db,
        instance,
        "Kakuma",
        "Settlement",
        {
            "populationFigure": [
                _fact("285000", document_id="kbd_a"),
                _fact("310000", document_id="kbd_b"),
            ]
        },
    )

    candidates, _ = service.find_fact_contradictions(db, instance)

    assert len(candidates) == 1
    assert candidates[0]["basis"] == "undated"
    assert candidates[0]["confidence"] == pytest.approx(0.7)


def test_different_dates_are_change_over_time_not_a_contradiction(kb):
    db, instance = kb
    from app.services.kb import service

    _entity(
        db,
        instance,
        "Kakuma",
        "Settlement",
        {
            "populationFigure": [
                _fact("285000", document_id="kbd_a", date="2024-01-15"),
                _fact("310000", document_id="kbd_b", date="2025-01-15"),
            ]
        },
    )

    candidates, suppressed = service.find_fact_contradictions(db, instance)

    assert candidates == []
    assert suppressed["superseded"] == 1


def test_one_document_disagreeing_with_itself_is_not_a_contradiction(kb):
    db, instance = kb
    from app.services.kb import service

    # A property that should be a set collapsed onto one node is an extraction
    # defect. Asking a curator to arbitrate it would hide the defect.
    _entity(
        db,
        instance,
        "Kakuma",
        "Settlement",
        {
            "populationFigure": [
                _fact("285000", document_id="kbd_same", date="2025-01-15"),
                _fact("310000", document_id="kbd_same", date="2025-01-15"),
            ]
        },
    )

    candidates, suppressed = service.find_fact_contradictions(db, instance)

    assert candidates == []
    assert suppressed["single_source"] == 1


def test_a_set_valued_property_is_not_a_contradiction(kb):
    db, instance = kb
    from app.services.kb import service

    # An activity with many sector codes: five distinct values on one node can
    # only be a set, whatever the dates say.
    _entity(
        db,
        instance,
        "XM-DAC-41121-2025",
        "Activity",
        {
            "sectorCode": [
                _fact(str(code), document_id=f"kbd_{code}", date="2025-01-15")
                for code in (111, 112, 113, 114, 115)
            ]
        },
    )

    candidates, suppressed = service.find_fact_contradictions(db, instance)

    assert candidates == []
    assert suppressed["multi_valued"] == 1


def test_repeated_facts_for_the_same_value_do_not_disagree(kb):
    db, instance = kb
    from app.services.kb import service

    _entity(
        db,
        instance,
        "Kakuma",
        "Settlement",
        {
            "populationFigure": [
                _fact("285000", document_id="kbd_a", date="2025-01-15"),
                _fact("285000", document_id="kbd_b", date="2025-01-15"),
            ]
        },
    )

    candidates, _ = service.find_fact_contradictions(db, instance)
    assert candidates == []


def test_scan_queues_a_contradiction_and_does_not_repeat_it(kb, monkeypatch):
    db, instance = kb
    from app.models.sql.kb import KBSuggestion
    from app.services.kb import service

    monkeypatch.setattr(service, "_mirror_version", lambda inst: None)
    _entity(
        db,
        instance,
        "Kakuma",
        "Settlement",
        {
            "populationFigure": [
                _fact("285000", document_id="kbd_a"),
                _fact("310000", document_id="kbd_b"),
            ]
        },
    )

    created = service.generate_suggestions(db, instance, actor="test")
    assert [item["type"] for item in created] == ["contradiction"]

    rows = (
        db.query(KBSuggestion)
        .filter(KBSuggestion.instance_id == instance.id, KBSuggestion.suggestion_type == "contradiction")
        .all()
    )
    assert len(rows) == 1
    payload = rows[0].payload
    assert payload["property"] == "populationFigure"
    assert payload["basis"] == "undated"
    assert sorted(str(option) for option in payload["options"]) == ["285000", "310000"]

    # A second scan sees the same pair and stays silent.
    service.generate_suggestions(db, instance, actor="test")
    rows = (
        db.query(KBSuggestion)
        .filter(KBSuggestion.instance_id == instance.id, KBSuggestion.suggestion_type == "contradiction")
        .all()
    )
    assert len(rows) == 1


def test_a_pending_pair_covers_a_wider_set_without_asking_twice(kb):
    db, instance = kb
    from app.services.kb import service

    entity = _entity(
        db,
        instance,
        "Kakuma",
        "Settlement",
        {
            "populationFigure": [
                _fact("285000", document_id="kbd_a"),
                _fact("310000", document_id="kbd_b"),
            ]
        },
    )

    pending = service._contradiction_suggestion(
        instance,
        entity,
        "populationFigure",
        entity.properties["populationFigure"],
        basis="undated",
        confidence=0.7,
    )
    db.add(pending)
    db.commit()

    # The same question, wider: a third source does not create a second row
    # while the first is still awaiting a decision.
    wider = list(entity.properties["populationFigure"]) + [
        _fact("295000", document_id="kbd_c")
    ]
    assert service._contradiction_known(db, instance, entity, "populationFigure", wider)

    # ...and neither does a narrower one: the pending row already covers it.
    assert service._contradiction_known(
        db,
        instance,
        entity,
        "populationFigure",
        list(entity.properties["populationFigure"]),
    )


def test_a_third_value_is_a_new_question_after_a_dismissal(kb):
    db, instance = kb
    from app.services.kb import service

    entity = _entity(
        db,
        instance,
        "Kakuma",
        "Settlement",
        {
            "populationFigure": [
                _fact("285000", document_id="kbd_a"),
                _fact("310000", document_id="kbd_b"),
            ]
        },
    )

    first = service._contradiction_suggestion(
        instance,
        entity,
        "populationFigure",
        entity.properties["populationFigure"],
        basis="undated",
        confidence=0.7,
    )
    first.status = "dismissed"
    db.add(first)
    db.commit()

    # The dismissed pair is not re-litigated...
    assert service._contradiction_known(
        db, instance, entity, "populationFigure", entity.properties["populationFigure"]
    )

    # ...but a third source with a third value is.
    facts = list(entity.properties["populationFigure"]) + [
        _fact("295000", document_id="kbd_c")
    ]
    assert not service._contradiction_known(db, instance, entity, "populationFigure", facts)
