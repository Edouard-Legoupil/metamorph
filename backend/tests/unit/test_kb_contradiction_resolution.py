"""Curation of a detected contradiction is recorded in the graph itself.

Accepting a contradiction suggestion must not just flip the suggestion status:
the chosen value is marked chosen and the rejected value is marked rejected in
the entity's fact history *and* in the indexed ``kb_facts`` rows (or, for a
single-valued relationship, the winning edge is confirmed and the losing edge
is rejected with the decision in its provenance). Readers and scans then use
only the accepted side, and a revert restores the exact prior state.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


ONTOLOGY = {
    "entity_types": [
        {"name": "Settlement", "label": "Settlement", "properties": []},
        {
            "name": "Country",
            "label": "Country",
            "properties": [
                {"name": "population", "label": "Population", "datatype": "integer"}
            ],
        },
    ],
    "relationships": [
        {
            "name": "locatedIn",
            "from": "Settlement",
            "to": "Country",
            "cardinality": "many-to-one",
        }
    ],
    "concept_schemes": [],
}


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
    monkeypatch.setattr(service, "ontology_document", lambda db_, instance_id: ONTOLOGY)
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


def _property_contradiction(db, instance, entity):
    from app.services.kb import facts as facts_lib, service

    history = list(entity.properties["populationFigure"])
    facts_lib.sync_property_facts(db, entity, "populationFigure", history)
    suggestion = service._contradiction_suggestion(
        instance,
        entity,
        "populationFigure",
        history,
        basis="undated",
        confidence=0.7,
    )
    db.add(suggestion)
    db.commit()
    return suggestion


def test_accepting_a_property_contradiction_records_the_choice_in_json_and_kb_facts(kb):
    from app.models.sql.kb import KBAuditEvent, KBEntity, KBFact
    from app.services.kb import facts as facts_lib, narrative, service

    db, instance = kb
    entity = KBEntity(
        instance_id=instance.id,
        entity_type="Settlement",
        name="Kakuma",
        properties={
            "populationFigure": [
                _fact("285000", document_id="kbd_a", title="April report"),
                _fact("310000", document_id="kbd_b", title="June report"),
            ]
        },
        provenance={"documents": ["kbd_a", "kbd_b"]},
        status="proposed",
    )
    db.add(entity)
    db.commit()
    suggestion = _property_contradiction(db, instance, entity)

    assert service.find_fact_contradictions(db, instance)[0], "conflict should be present before curation"

    # Accepting without choosing a value must be refused and must not apply.
    with pytest.raises(ValueError, match="Choose which value"):
        service.resolve_suggestion(db, instance, suggestion.id, decision="accept", actor="user:curator")
    db.refresh(suggestion)
    assert suggestion.status == "pending"

    resolved = service.resolve_suggestion(
        db,
        instance,
        suggestion.id,
        decision="accept",
        chosen_value="310000",
        reason="June report supersedes April",
        actor="user:curator",
    )
    assert resolved["status"] == "applied"
    payload = resolved["payload"]
    assert payload["chosen_value"] == "310000"
    assert payload["arbitration"]["kind"] == "property"
    assert payload["arbitration"]["chosen_value"] == "310000"
    assert payload["arbitration"]["rejected_values"] == ["285000"]
    assert payload["arbitration"]["previous"], "previous arbitration state saved for revert"

    # The entity's materialised fact history carries the decision.
    db.refresh(entity)
    history = entity.properties["populationFigure"]
    chosen = next(fact for fact in history if fact["value"] == "310000")
    rejected = next(fact for fact in history if fact["value"] == "285000")
    assert chosen["arbitrated"] is True
    assert chosen["arbitration"] == "chosen"
    assert chosen["arbitration_suggestion_id"] == suggestion.id
    assert chosen["arbitrated_by"] == "user:curator"
    assert chosen["arbitration_reason"] == "June report supersedes April"
    assert rejected["arbitrated"] is False
    assert rejected["arbitration"] == "rejected"
    assert rejected["arbitration_suggestion_id"] == suggestion.id

    # The indexed fact table records the same decision.
    rows = {
        row.value_text: row
        for row in db.query(KBFact)
        .filter(KBFact.entity_id == entity.id, KBFact.property == "populationFigure")
        .all()
    }
    assert rows["310000"].arbitration == "chosen"
    assert rows["285000"].arbitration == "rejected"
    assert rows["285000"].arbitration_suggestion_id == suggestion.id
    assert rows["285000"].arbitrated_by == "user:curator"
    assert rows["285000"].arbitrated_at is not None

    # An audit row records the arbitration.
    audit = (
        db.query(KBAuditEvent)
        .filter(KBAuditEvent.event_type == "contradiction_resolved")
        .one()
    )
    assert audit.detail["chosen_value"] == "310000"
    assert audit.detail["rejected_values"] == ["285000"]
    assert audit.detail["suggestion_id"] == suggestion.id

    # The scan no longer proposes the resolved conflict, and card/narrative
    # evidence presents only the accepted value.
    assert service.find_fact_contradictions(db, instance)[0] == []
    evidence = narrative._graph_facts(db, instance.id, entity, set(), 20, complete=True)
    texts = " | ".join(item.text for item in evidence)
    assert "310000" in texts
    assert "285000" not in texts


def test_reverting_a_property_contradiction_restores_the_graph(kb):
    from app.models.sql.kb import KBEntity, KBFact
    from app.services.kb import service

    db, instance = kb
    entity = KBEntity(
        instance_id=instance.id,
        entity_type="Settlement",
        name="Kakuma",
        properties={
            "populationFigure": [
                _fact("285000", document_id="kbd_a"),
                _fact("310000", document_id="kbd_b"),
            ]
        },
        provenance={"documents": []},
        status="proposed",
    )
    db.add(entity)
    db.commit()
    suggestion = _property_contradiction(db, instance, entity)
    service.resolve_suggestion(
        db, instance, suggestion.id, decision="accept", chosen_value="285000", actor="user:curator"
    )
    reverted = service.revert_suggestion(db, instance, suggestion.id, actor="user:curator", reason="wrong source")
    assert reverted["status"] == "reverted"

    db.refresh(entity)
    history = entity.properties["populationFigure"]
    assert all("arbitration" not in fact and "arbitrated" not in fact for fact in history)
    rows = (
        db.query(KBFact)
        .filter(KBFact.entity_id == entity.id, KBFact.property == "populationFigure")
        .all()
    )
    assert all(row.arbitration is None for row in rows)
    candidates, _ = service.find_fact_contradictions(db, instance)
    assert len(candidates) == 1, "a reverted arbitration reopens the conflict"
    assert not service._contradiction_known(db, instance, entity, "populationFigure", candidates[0]["facts"])


def test_accepting_a_relationship_contradiction_records_confirmed_and_rejected_edges(kb):
    from app.models.sql.kb import KBEntity, KBRelationship
    from app.services.kb import eligibility, service

    db, instance = kb
    subject = KBEntity(
        instance_id=instance.id, entity_type="Settlement", name="Kakuma",
        properties={}, status="proposed",
    )
    kenya = KBEntity(
        instance_id=instance.id, entity_type="Country", name="Kenya",
        properties={}, status="proposed",
    )
    uganda = KBEntity(
        instance_id=instance.id, entity_type="Country", name="Uganda",
        properties={}, status="proposed",
    )
    db.add_all([subject, kenya, uganda])
    db.flush()
    edges = {}
    for target, doc in ((kenya, "kbd_a"), (uganda, "kbd_b")):
        edge = KBRelationship(
            instance_id=instance.id,
            subject_id=subject.id,
            predicate="locatedIn",
            object_id=target.id,
            properties={},
            provenance={"documents": [doc]},
            confidence=0.8,
            status="proposed",
        )
        db.add(edge)
        edges[target.name] = edge
    db.commit()

    candidates = service.find_relationship_contradictions(db, instance)
    assert len(candidates) == 1
    suggestion = service._contradiction_suggestion(
        instance, subject, "locatedIn", candidates[0]["facts"],
        basis="single_valued_relation", confidence=0.85,
    )
    db.add(suggestion)
    db.commit()

    with pytest.raises(ValueError, match="Choose which value"):
        service.resolve_suggestion(db, instance, suggestion.id, decision="accept", actor="user:curator")

    resolved = service.resolve_suggestion(
        db,
        instance,
        suggestion.id,
        decision="accept",
        chosen_value="Kenya",
        reason="verified against the settlement profile",
        actor="user:curator",
    )
    assert resolved["status"] == "applied"
    assert resolved["payload"]["arbitration"]["kind"] == "relationship"
    assert resolved["payload"]["arbitration"]["chosen_value"] == "Kenya"

    db.refresh(edges["Kenya"])
    db.refresh(edges["Uganda"])
    assert edges["Kenya"].status == "confirmed"
    assert edges["Uganda"].status == "rejected"
    assert edges["Kenya"].provenance["arbitration"]["decision"] == "chosen"
    assert edges["Uganda"].provenance["arbitration"]["decision"] == "rejected"
    assert edges["Uganda"].provenance["arbitration"]["suggestion_id"] == suggestion.id
    assert edges["Uganda"].provenance["arbitration"]["arbitrated_by"] == "user:curator"

    assert service.find_relationship_contradictions(db, instance) == []
    visible = eligibility.typed_relationships(db, instance.id, subject)
    assert [edge.object_id for edge in visible] == [kenya.id], "rejected edge is not graph evidence"

    reverted = service.revert_suggestion(
        db, instance, suggestion.id, actor="user:curator", reason="re-checking"
    )
    assert reverted["status"] == "reverted"
    db.refresh(edges["Kenya"])
    db.refresh(edges["Uganda"])
    assert edges["Kenya"].status == "proposed"
    assert edges["Uganda"].status == "proposed"
    assert "arbitration" not in (edges["Kenya"].provenance or {})
    assert "arbitration" not in (edges["Uganda"].provenance or {})
    assert len(service.find_relationship_contradictions(db, instance)) == 1


def test_accepting_a_contradiction_with_a_value_not_in_the_facts_is_refused(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    entity = KBEntity(
        instance_id=instance.id, entity_type="Settlement", name="Kakuma",
        properties={
            "populationFigure": [
                _fact("285000", document_id="kbd_a"),
                _fact("310000", document_id="kbd_b"),
            ]
        },
        status="proposed",
    )
    db.add(entity)
    db.commit()
    suggestion = _property_contradiction(db, instance, entity)
    with pytest.raises(ValueError, match="does not match"):
        service.resolve_suggestion(
            db, instance, suggestion.id, decision="accept", chosen_value="999999", actor="user:curator"
        )
    db.refresh(suggestion)
    assert suggestion.status == "pending"
