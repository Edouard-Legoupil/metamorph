"""Bulk graph indexing: same results, batched writes.

A record-style document can declare thousands of entities, triples and property
facts. ``index_document`` resolves them per document with one candidate load per
entity type, one entity flush, one relationship lookup/insert, one property-fact
sync and one mention insert. These tests pin both the results (entities, edges,
facts, mentions, audits, inverse/symmetric edges) and the batching itself (the
number of SQL statements must not scale with the number of rows).
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker


ONTOLOGY = {
    "entity_types": [
        {
            "name": "Country",
            "label": "Country",
            "properties": [
                {"name": "iso3", "label": "ISO3", "datatype": "string"},
                {"name": "population", "label": "Population", "datatype": "integer"},
            ],
        },
        {
            "name": "Settlement",
            "label": "Settlement",
            "properties": [
                {"name": "populationFigure", "label": "Population Figure", "datatype": "integer"},
            ],
        },
        {"name": "Organisation", "label": "Organisation", "properties": []},
    ],
    "relationships": [
        {
            "name": "locatedIn",
            "from": "Settlement",
            "to": "Country",
            "cardinality": "many-to-one",
            "inverse_of": "contains",
        },
        {"name": "contains", "from": "Country", "to": "Settlement"},
        {
            "name": "partnerOf",
            "from": "Organisation",
            "to": "Organisation",
            "symmetric": True,
            "cardinality": "many-to-many",
        },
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
        yield db, instance, engine
    finally:
        db.close()
        engine.dispose()


def _doc(db, instance, title, *, entities, triples, properties, text=""):
    from app.models.sql.kb import KBRegistryDocument

    doc = KBRegistryDocument(
        instance_id=instance.id,
        canonical_url=f"upload:{title}",
        content_hash=f"hash-{title}",
        title=title,
        content_type="application/json",
        status="ingested",
        crawl_metadata={
            "entities": entities,
            "triples": triples,
            "properties": properties,
            "extraction": {"method": "rules+xml"},
        },
        content_text=text,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc


def _label(index: int) -> str:
    """Two-letter alphabetical suffix (valid in an entity name; digits are not)."""
    return "Q" + chr(65 + (index // 26) % 26) + chr(65 + index % 26)


def _record_document(count: int):
    countries = [f"Kenya {_label(index)}" for index in range(count)]
    settlements = [f"Kakuma {_label(index)}" for index in range(count)]
    entities = [
        {"name": name, "entity_type": "Country", "confidence": 0.8}
        for name in countries
    ] + [
        {"name": name, "entity_type": "Settlement", "confidence": 0.8}
        for name in settlements
    ] + [
        {"name": "ECHO", "entity_type": "Organisation", "confidence": 0.8},
        {"name": "UNHCR", "entity_type": "Organisation", "confidence": 0.8},
    ]
    triples = [
        {
            "subject": settlement,
            "subject_type": "Settlement",
            "predicate": "locatedIn",
            "object": country,
            "object_type": "Country",
            "confidence": 0.8,
        }
        for settlement, country in zip(settlements, countries)
    ] + [
        {
            "subject": "ECHO",
            "subject_type": "Organisation",
            "predicate": "partnerOf",
            "object": "UNHCR",
            "object_type": "Organisation",
            "confidence": 0.8,
        }
    ]
    properties = []
    for index, country in enumerate(countries):
        properties.append(
            {
                "entity": country,
                "entity_type": "Country",
                "property": "iso3",
                "value": f"K{index:02d}",
                "datatype": "string",
                "fact_date": "2024-01-01",
                "confidence": 0.9,
            }
        )
        properties.append(
            {
                "entity": country,
                "entity_type": "Country",
                "property": "population",
                "value": str(1000 + index),
                "datatype": "integer",
                "fact_date": "2024-01-01",
                "confidence": 0.9,
            }
        )
    for index, settlement in enumerate(settlements):
        properties.append(
            {
                "entity": settlement,
                "entity_type": "Settlement",
                "property": "populationFigure",
                "value": str(50 + index),
                "datatype": "integer",
                "fact_date": None,
                "confidence": 0.8,
            }
        )
    text = " ".join(countries + settlements + ["ECHO", "UNHCR"])
    return entities, triples, properties, text


def test_bulk_indexing_produces_every_node_edge_fact_and_mention(kb):
    from app.models.sql.kb import (
        KBAuditEvent,
        KBEntity,
        KBEntityMention,
        KBFact,
        KBRegistryDocument,
        KBRelationship,
    )
    from app.services.kb import service

    db, instance, _engine = kb
    count = 120
    entities, triples, properties, text = _record_document(count)
    doc = _doc(
        db,
        instance,
        "bulk record",
        entities=entities,
        triples=triples,
        properties=properties,
        text=text,
    )

    result = service.index_document(db, instance, doc, actor="test")

    # Declarations (2 * count + 2 orgs) + triples (count + 1) counted exactly as
    # the per-entity implementation did.
    expected_declared_triples = len(entities) + len(triples)
    assert result["entities"] == expected_declared_triples
    # count locatedIn + count materialised inverse contains + 2 symmetric partnerOf
    assert result["relationships"] == count + count + 2

    assert db.query(KBEntity).count() == len(entities)
    assert db.query(KBRelationship).count() == count + count + 2
    assert db.query(KBFact).count() == len(properties)
    mentions = db.query(KBEntityMention).count()
    assert mentions == len(entities), "every entity named in the text has one mention"

    predicates = {
        row[0]
        for row in db.query(KBRelationship.predicate).distinct().all()
    }
    assert predicates == {"locatedIn", "contains", "partnerOf"}
    # Symmetric partnerOf was materialised in both directions.
    partner_edges = (
        db.query(KBRelationship)
        .filter(KBRelationship.predicate == "partnerOf")
        .all()
    )
    assert len(partner_edges) == 2
    assert {edge.subject_id for edge in partner_edges}.__len__() == 2

    # One entity_created audit per new node, plus the document_indexed event.
    created = (
        db.query(KBAuditEvent)
        .filter(KBAuditEvent.event_type == "entity_created")
        .count()
    )
    assert created == len(entities)

    registration = (db.get(KBRegistryDocument, doc.id).crawl_metadata or {}).get(
        "graph_registration"
    )
    assert registration["relationships_seen"] == len(triples)
    assert registration["relationships"] == count + count + 2

    # Re-indexing is refused once the document is marked indexed.
    again = service.index_document(db, instance, db.get(KBRegistryDocument, doc.id), actor="test")
    assert again["skipped"] is True


def test_bulk_indexing_statement_count_does_not_scale_with_rows(kb):
    from app.services.kb import service

    db, instance, engine = kb
    count = 150
    entities, triples, properties, text = _record_document(count)
    doc = _doc(
        db,
        instance,
        "statement count",
        entities=entities,
        triples=triples,
        properties=properties,
        text=text,
    )

    statements = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        service.index_document(db, instance, doc, actor="test")
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    rows_written = len(entities) + len(triples) + len(properties)
    # The old path issued at least one statement (often several) per entity and
    # per property fact — thousands for this document. The batched path is a
    # small constant number of statements plus a few type/cache reads.
    assert rows_written > 600
    assert len(statements) < 80, f"expected batched statements, got {len(statements)}"


def test_bulk_property_history_records_same_date_contradiction(kb):
    from app.models.sql.kb import KBEntity, KBFact, KBSuggestion
    from app.services.kb import service

    db, instance, _engine = kb
    base_entities = [{"name": "Kenya", "entity_type": "Country", "confidence": 0.9}]
    first = _doc(
        db,
        instance,
        "first",
        entities=base_entities,
        triples=[],
        properties=[
            {
                "entity": "Kenya",
                "entity_type": "Country",
                "property": "population",
                "value": "285000",
                "datatype": "integer",
                "fact_date": "2024-01-01",
                "confidence": 0.9,
            }
        ],
    )
    service.index_document(db, instance, first, actor="test")

    second = _doc(
        db,
        instance,
        "second",
        entities=base_entities,
        triples=[],
        properties=[
            {
                "entity": "Kenya",
                "entity_type": "Country",
                "property": "population",
                "value": "310000",
                "datatype": "integer",
                "fact_date": "2024-01-01",
                "confidence": 0.9,
            }
        ],
    )
    service.index_document(db, instance, second, actor="test")

    entity = db.query(KBEntity).filter_by(name="Kenya", entity_type="Country").one()
    assert db.query(KBEntity).count() == 1
    history = (entity.properties or {})["population"]
    assert [str(fact["value"]) for fact in history] == ["285000", "310000"]
    assert db.query(KBFact).filter(KBFact.entity_id == entity.id).count() == 2
    contradictions = (
        db.query(KBSuggestion)
        .filter(KBSuggestion.suggestion_type == "contradiction")
        .all()
    )
    assert len(contradictions) == 1
    assert contradictions[0].payload["property"] == "population"


def test_reindexing_replaces_the_documents_previous_contribution(kb):
    """Re-indexing must retire what the document previously put in the graph.

    The first IATI re-extraction left the old 2,217 transaction nodes and their
    evidence-less facts in place beside the new ones, because indexing only
    added. A forced re-index now strips the document's prior contribution.
    """
    from app.models.sql.kb import KBEntity, KBFact, KBRegistryDocument, KBRelationship
    from app.services.kb import service

    db, instance, _engine = kb
    doc = _doc(
        db,
        instance,
        "replace",
        entities=[
            {"name": "Kenya", "entity_type": "Country", "confidence": 0.9},
            {"name": "Old Settlement", "entity_type": "Settlement", "confidence": 0.9},
        ],
        triples=[
            {
                "subject": "Old Settlement",
                "subject_type": "Settlement",
                "predicate": "locatedIn",
                "object": "Kenya",
                "object_type": "Country",
            }
        ],
        properties=[
            {
                "entity": "Kenya",
                "entity_type": "Country",
                "property": "population",
                "value": "285000",
                "datatype": "integer",
                "fact_date": "2024-01-01",
            },
            {
                "entity": "Old Settlement",
                "entity_type": "Settlement",
                "property": "populationFigure",
                "value": "50",
                "datatype": "integer",
                "fact_date": "2024-01-01",
            },
        ],
        text="Old Settlement Kenya",
    )
    service.index_document(db, instance, doc, actor="test")

    # The new extraction no longer produces "Old Settlement".
    doc = db.get(KBRegistryDocument, doc.id)
    doc.crawl_metadata = {
        **(doc.crawl_metadata or {}),
        "entities": [{"name": "Kenya", "entity_type": "Country", "confidence": 0.9}],
        "triples": [],
        "properties": [
            {
                "entity": "Kenya",
                "entity_type": "Country",
                "property": "population",
                "value": "290000",
                "datatype": "integer",
                "fact_date": "2025-01-01",
            }
        ],
        "indexed": False,
    }
    db.commit()

    out = service.index_document(db, instance, doc, actor="test", force=True)
    assert out["retired"] is not None
    assert db.query(KBEntity).filter(KBEntity.name == "Old Settlement").count() == 0
    assert db.query(KBRelationship).filter(KBRelationship.predicate == "locatedIn").count() == 0
    kenya = db.query(KBEntity).filter(KBEntity.name == "Kenya").one()
    values = [r.value_text for r in db.query(KBFact).filter(KBFact.entity_id == kenya.id).all()]
    assert values == ["290000"]
    history = kenya.properties.get("population") or []
    assert [str(f["value"]) for f in history] == ["290000"]


def test_a_same_value_fact_gains_new_evidence_on_reindex(kb):
    """Keeping the old history entry verbatim meant a fact written before
    evidence existed never gained its snippet on re-extraction."""
    from app.models.sql.kb import KBEntity, KBFact, KBRegistryDocument
    from app.services.kb import service

    db, instance, _engine = kb
    fact = {
        "entity": "Kenya",
        "entity_type": "Country",
        "property": "population",
        "value": "285000",
        "datatype": "integer",
        "fact_date": "2024-01-01",
    }
    doc = _doc(
        db,
        instance,
        "evidence",
        entities=[{"name": "Kenya", "entity_type": "Country"}],
        triples=[],
        properties=[fact],
    )
    service.index_document(db, instance, doc, actor="test")
    kenya = db.query(KBEntity).filter(KBEntity.name == "Kenya").one()
    row = db.query(KBFact).filter(KBFact.entity_id == kenya.id).one()
    assert row.evidence_text is None

    doc = db.get(KBRegistryDocument, doc.id)
    doc.crawl_metadata = {
        **(doc.crawl_metadata or {}),
        "properties": [{**fact, "evidence": "population: 285000", "evidence_method": "xml", "evidence_status": "unchecked"}],
        "indexed": False,
    }
    db.commit()
    service.index_document(db, instance, doc, actor="test", force=True)

    row = db.query(KBFact).filter(KBFact.entity_id == kenya.id).one()
    assert row.evidence_text == "population: 285000"
    assert row.evidence_method == "xml"
    assert row.evidence_status == "unchecked"


def test_two_values_from_one_document_are_not_a_contradiction(kb):
    """One document disagreeing with itself is an extraction artefact, not two
    sources disagreeing. IATI period observations/repeated elements produced
    120k such suggestions from a single re-extraction."""
    from app.models.sql.kb import KBSuggestion
    from app.services.kb import service

    db, instance, _engine = kb
    doc = _doc(
        db,
        instance,
        "single-source",
        entities=[{"name": "Kenya", "entity_type": "Country", "confidence": 0.9}],
        triples=[],
        properties=[
            {
                "entity": "Kenya",
                "entity_type": "Country",
                "property": "population",
                "value": "285000",
                "datatype": "integer",
                "fact_date": "2024-01-01",
            },
            {
                "entity": "Kenya",
                "entity_type": "Country",
                "property": "population",
                "value": "310000",
                "datatype": "integer",
                "fact_date": "2024-01-01",
            },
        ],
    )
    service.index_document(db, instance, doc, actor="test")
    assert db.query(KBSuggestion).filter(KBSuggestion.suggestion_type == "contradiction").count() == 0


def test_identifier_shaped_names_skip_the_fuzzy_scan(kb, monkeypatch):
    """Generated record names (`Transaction AME-RB 1`, `Observation … 2024 …`)
    match exactly / by key only; comparing whole record families pairwise is
    quadratic and proposes merges between distinct rows."""
    from app.models.sql.kb import KBEntity, KBSuggestion
    from app.services.kb import service

    # The one candidate that survives the identifier guard reaches the
    # second-turn review; this test is about the guard, so answer "merge"
    # without a model endpoint.
    monkeypatch.setattr(
        service.merge_review,
        "review",
        lambda *a, **k: {
            "verdict": "merge",
            "rationale": "same synonym",
            "checked": True,
            "model": "stub",
        },
    )
    monkeypatch.setattr(
        service.merge_review,
        "available",
        lambda *a, **k: True,
    )

    db, instance, _engine = kb
    first = _doc(
        db,
        instance,
        "record 1",
        entities=[{"name": "Kenya 1", "entity_type": "Country", "confidence": 0.9}],
        triples=[],
        properties=[],
    )
    service.index_document(db, instance, first, actor="test")

    second = _doc(
        db,
        instance,
        "record 2",
        entities=[
            {"name": "Kenya 2", "entity_type": "Country", "confidence": 0.9},
            {"name": "Underfunded Emergencies", "entity_type": "Country", "confidence": 0.9},
        ],
        triples=[],
        properties=[],
    )
    provisional = _doc(
        db,
        instance,
        "prose",
        entities=[{"name": "Underfunded Emergency", "entity_type": "Country", "confidence": 0.9}],
        triples=[],
        properties=[],
    )
    service.index_document(db, instance, provisional, actor="test")
    service.index_document(db, instance, second, actor="test")

    numbered = db.query(KBEntity).filter_by(name="Kenya 2").one()
    assert numbered.low_confidence_merge is False
    assert (
        db.query(KBSuggestion)
        .filter(KBSuggestion.suggestion_type == "entity_merge")
        .filter(KBSuggestion.payload.isnot(None))
        .count()
        == 1
    ), "only the prose paraphrase is proposed, not the numbered sibling"
    paraphrased = db.query(KBEntity).filter_by(name="Underfunded Emergencies").one()
    assert paraphrased.low_confidence_merge is True


def test_a_merge_candidate_the_review_does_not_confirm_is_withheld(kb, monkeypatch):
    """Similarity finds candidates; a second model turn confirms them. A
    candidate the review calls distinct, uncertain, or cannot assess never
    becomes a merge proposal and is audited as withheld."""
    from app.models.sql.kb import KBAuditEvent, KBSuggestion
    from app.services.kb import service

    db, instance, _engine = kb
    first = _doc(
        db,
        instance,
        "first",
        entities=[{"name": "Underfunded Emergency", "entity_type": "Country", "confidence": 0.9}],
        triples=[],
        properties=[],
    )
    second = _doc(
        db,
        instance,
        "second",
        entities=[{"name": "Underfunded Emergencies", "entity_type": "Country", "confidence": 0.9}],
        triples=[],
        properties=[],
    )
    service.index_document(db, instance, first, actor="test")
    monkeypatch.setattr(service.merge_review, "available", lambda *a, **k: True)
    monkeypatch.setattr(
        service.merge_review,
        "review",
        lambda *a, **k: {
            "verdict": "distinct",
            "rationale": "different countries",
            "checked": True,
            "model": "stub",
        },
    )
    service.index_document(db, instance, second, actor="test")

    assert (
        db.query(KBSuggestion)
        .filter(KBSuggestion.suggestion_type == "entity_merge")
        .count()
        == 0
    ), "similarity alone must not queue a merge the review rejected"
    withheld = (
        db.query(KBAuditEvent)
        .filter(KBAuditEvent.event_type == "merge_proposal_withheld")
        .all()
    )
    assert len(withheld) == 1
    assert withheld[0].detail["verdict"] == "distinct"
    assert withheld[0].detail["source_name"] == "Underfunded Emergencies"


def test_a_merge_candidate_with_no_review_model_is_withheld(kb, monkeypatch):
    """When no model endpoint is configured the candidate is not queued on
    similarity alone: the flag stays on the node and the reason is audited."""
    from app.models.sql.kb import KBEntity, KBSuggestion
    from app.services.kb import service

    db, instance, _engine = kb
    monkeypatch.setattr(service.merge_review, "available", lambda *a, **k: False)
    first = _doc(
        db,
        instance,
        "first",
        entities=[{"name": "Underfunded Emergency", "entity_type": "Country", "confidence": 0.9}],
        triples=[],
        properties=[],
    )
    second = _doc(
        db,
        instance,
        "second",
        entities=[{"name": "Underfunded Emergencies", "entity_type": "Country", "confidence": 0.9}],
        triples=[],
        properties=[],
    )
    service.index_document(db, instance, first, actor="test")
    service.index_document(db, instance, second, actor="test")
    assert (
        db.query(KBSuggestion)
        .filter(KBSuggestion.suggestion_type == "entity_merge")
        .count()
        == 0
    )
    flagged = db.query(KBEntity).filter_by(name="Underfunded Emergencies").one()
    assert flagged.low_confidence_merge is True


def test_a_first_index_does_not_retire_anything(kb):
    """Extraction clears graph_registration to None; a first index must not
    treat that as 'was indexed before' and run the retirement pass."""
    from app.models.sql.kb import KBAuditEvent
    from app.services.kb import service

    db, instance, _engine = kb
    doc = _doc(
        db,
        instance,
        "first index",
        entities=[{"name": "Kenya", "entity_type": "Country", "confidence": 0.9}],
        triples=[],
        properties=[],
    )
    doc.crawl_metadata = {**(doc.crawl_metadata or {}), "graph_registration": None, "indexed": False}
    db.commit()
    service.index_document(db, instance, doc, actor="test", force=True)
    retired = (
        db.query(KBAuditEvent)
        .filter(KBAuditEvent.event_type == "document_contribution_retired")
        .count()
    )
    assert retired == 0

    # A re-index after the registration was written does retire.
    service.index_document(db, instance, doc, actor="test", force=True)
    retired = (
        db.query(KBAuditEvent)
        .filter(KBAuditEvent.event_type == "document_contribution_retired")
        .count()
    )
    assert retired == 1


def test_index_progress_is_cumulative_across_sub_stages(kb):
    """Sub-stages each end at 100%; mapped onto one indexing segment that
    pinned the bar at its end after the first sub-stage. The pass now reports
    one cumulative percentage that moves through every sub-stage."""
    from app.services.kb import service

    db, instance, _engine = kb
    count = 20
    entities, triples, properties, text = _record_document(count)
    doc = _doc(
        db,
        instance,
        "progress",
        entities=entities,
        triples=triples,
        properties=properties,
        text=text,
    )
    events = []
    service.index_document(
        db,
        instance,
        doc,
        actor="test",
        on_progress=lambda stage, done, total: events.append((stage, done, total)),
    )
    values = [done for _, done, _ in events]
    assert all(total == 100 for _, _, total in events)
    assert values == sorted(values), "progress never goes backwards"
    assert values[0] == 0 and values[-1] == 100
    # The bar moves during entity registration (not only at 100).
    assert any(0 < v < 100 for v in values)
    stages = {stage.split(":")[0] for stage, _, _ in events}
    assert "registering declared entities" in stages
    assert "resolving relationships" in stages
    assert "recording property facts" in stages


def test_extraction_preserves_the_durable_indexed_marker(kb, monkeypatch):
    """A document indexed before ``graph_indexed`` existed carries only
    ``graph_registration``. Extraction clears that record so the next index
    rebuilds, but it must not lose the fact that the document has rows in the
    graph — otherwise the following index stacks a second contribution instead
    of retiring the first."""
    from app.models.sql.kb import KBAuditEvent
    from app.services.kb import service
    from app.services.kb.extraction import ExtractionResult

    db, instance, _engine = kb
    doc = _doc(
        db,
        instance,
        "legacy",
        entities=[],
        triples=[],
        properties=[],
        text="## Country: Kenya\n",
    )
    doc.crawl_metadata = {
        **(doc.crawl_metadata or {}),
        "indexed": True,
        "graph_registration": {"entities": 1, "relationships": 0},
    }
    db.commit()

    def fake_extract(*args, **kwargs):
        return ExtractionResult(
            entities=[{"name": "Kenya", "entity_type": "Country", "confidence": 0.9}],
            triples=[],
            properties=[],
            ontology_version=1,
        )

    monkeypatch.setattr(service.extraction_lib, "extract_document", fake_extract)
    service.extract_document_record(db, instance, doc, actor="test", force=True)
    db.refresh(doc)
    assert doc.crawl_metadata.get("graph_registration") is None
    assert doc.crawl_metadata.get("graph_indexed") is True, (
        "the fact that the document was indexed must survive extraction"
    )

    service.index_document(db, instance, doc, actor="test", force=True)
    retired = (
        db.query(KBAuditEvent)
        .filter(KBAuditEvent.event_type == "document_contribution_retired")
        .count()
    )
    assert retired == 1
