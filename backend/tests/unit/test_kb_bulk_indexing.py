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
