"""Graph normalisation, ontology semantics and PDF table recovery.

Covers the optimisations from the graph review:
* inherited properties are valid at index time;
* relationship declarations enforce domain/range;
* single-valued relationships surface conflicts;
* facts are mirrored into the indexed kb_facts table and the SQL contradiction
  scan reads them;
* ontology versions materialise into a queryable term table;
* PDF table reconstruction keeps table rows instead of flattening them to prose.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


def _docs():
    return [
        {
            "subject": "Kakuma",
            "subject_type": "Settlement",
            "predicate": "locatedIn",
            "object": "Kenya",
            "object_type": "Country",
            "confidence": 0.8,
        }
    ]


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from app.models.sql.kb import KBBase, KBInstance

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    instance = KBInstance(name="KB", slug="kb", database_name="kb")
    session.add(instance)
    session.commit()
    session.refresh(instance)
    from app.services.kb import service

    monkeypatch.setattr(service, "_mirror_version", lambda inst: None)
    try:
        yield session, instance
    finally:
        session.close()
        engine.dispose()


def test_inherited_properties_are_valid_for_subclasses():
    from app.services.kb import service

    document = {
        "entity_types": [
            {"name": "Entity", "properties": [{"name": "identifier"}]},
            {
                "name": "GeographicEntity",
                "parent": "Entity",
                "properties": [{"name": "populationFigure", "datatype": "integer"}],
            },
            {"name": "Country", "parent": "GeographicEntity", "properties": [{"name": "iso3"}]},
            {"name": "Unrelated", "parent": "Entity", "properties": []},
        ],
        "global_properties": [{"name": "createdAt"}],
        "relationships": [],
    }
    props = service._type_properties(document, "Country")
    assert "iso3" in props
    assert "populationFigure" in props, "a subclass must inherit its ancestor's properties"
    assert "identifier" in props
    assert "createdAt" in props
    assert "populationFigure" not in service._type_properties(document, "Unrelated")


def test_relation_domain_range_accepts_subclasses_and_refuses_wrong_types():
    from app.services.kb.extraction import relation_type_error

    document = {
        "entity_types": [
            {"name": "Entity"},
            {"name": "Place", "parent": "Entity"},
            {"name": "Settlement", "parent": "Place"},
            {"name": "Country", "parent": "Place"},
            {"name": "Organisation", "parent": "Entity"},
        ],
        "relationships": [
            {"name": "locatedIn", "from": "Place", "to": "Country", "cardinality": "many-to-one"}
        ],
    }
    assert relation_type_error(document, "locatedIn", "Settlement", "Country") is None
    assert "subject type" in (relation_type_error(document, "locatedIn", "Organisation", "Country") or "")
    assert "object type" in (relation_type_error(document, "locatedIn", "Settlement", "Organisation") or "")
    assert relation_type_error(document, "unknownPredicate", "Organisation", "Country") is None


def test_extraction_rejects_a_triple_outside_the_declared_domain_range():
    from app.services.kb import extraction

    ontology = {
        "entity_types": [
            {"name": "Entity", "properties": []},
            {"name": "Place", "parent": "Entity", "properties": []},
            {"name": "Settlement", "parent": "Place", "properties": []},
            {"name": "Country", "parent": "Place", "properties": []},
            {"name": "Organisation", "parent": "Entity", "properties": []},
        ],
        "relationships": [
            {"name": "locatedIn", "from": "Place", "to": "Country", "cardinality": "many-to-one"}
        ],
    }

    # Use the module's own stubbed client pattern via monkeypatch would be cleaner;
    # call the validation path directly instead of a live model call.
    from app.services.kb import extraction as ex

    index = ex.OntologyIndex.build(ontology)
    triples = [
        {"subject": "Kakuma", "subject_type": "Settlement", "predicate": "locatedIn", "object": "Kenya", "object_type": "Country", "confidence": 0.8},
        {"subject": "Kakuma", "subject_type": "Settlement", "predicate": "locatedIn", "object": "UNHCR", "object_type": "Organisation", "confidence": 0.8},
    ]
    entities = [
        {"name": "Kakuma", "entity_type": "Settlement", "confidence": 0.8},
        {"name": "Kenya", "entity_type": "Country", "confidence": 0.8},
        {"name": "UNHCR", "entity_type": "Organisation", "confidence": 0.8},
    ]
    result = ex.ExtractionResult(ontology_version=1, entities=entities, triples=triples)
    validated = ex._validate_facts(result, index)
    kept = validated.triples
    assert any(t["object"] == "Kenya" for t in kept)
    assert not any(t["object"] == "UNHCR" for t in kept)
    assert any("expects object type" in str(r) for r in validated.rejected)


def test_facts_are_mirrored_into_kb_facts_and_sql_scan_finds_disagreement(db):
    from app.models.sql.kb import KBEntity, KBFact
    from app.services.kb import facts, service

    session, instance = db
    entity = KBEntity(
        instance_id=instance.id,
        entity_type="Settlement",
        name="Kakuma",
        properties={},
        provenance={"documents": []},
        status="proposed",
    )
    session.add(entity)
    session.commit()

    for value, doc in (("285,000", "kbd_a"), ("310,000", "kbd_b")):
        history = list((entity.properties or {}).get("populationFigure") or [])
        fact = {
            "value": value,
            "datatype": "integer",
            "date": None,
            "source_document_id": doc,
            "source_title": doc,
            "source_url": None,
            "confidence": 0.8,
            "stale": False,
            "orphaned": False,
        }
        history.append(fact)
        entity.properties = {**(entity.properties or {}), "populationFigure": history}
        facts.sync_property_facts(session, entity, "populationFigure", history)
        session.commit()
    assert session.query(KBFact).filter(KBFact.entity_id == entity.id).count() == 2

    candidates, suppressed = service.find_fact_contradictions(session, instance)
    assert len(candidates) == 1
    assert candidates[0]["property"] == "populationFigure"
    assert candidates[0]["basis"] == "undated"
    assert suppressed["multi_valued"] == 0


def test_single_valued_relationship_conflict_is_detected(db, monkeypatch):
    from app.models.sql.kb import KBEntity, KBRelationship
    from app.services.kb import service

    session, instance = db
    ontology_document = {
        "entity_types": [
            {"name": "Settlement", "properties": []},
            {"name": "Country", "properties": []},
        ],
        "relationships": [
            {"name": "locatedIn", "from": "Settlement", "to": "Country", "cardinality": "many-to-one"},
            {"name": "hasTag", "from": "Settlement", "to": "Country", "cardinality": "many-to-many"},
        ],
    }
    monkeypatch.setattr(service, "ontology_document", lambda db_, id_: ontology_document)
    subject = KBEntity(instance_id=instance.id, entity_type="Settlement", name="Kakuma")
    kenya = KBEntity(instance_id=instance.id, entity_type="Country", name="Kenya")
    uganda = KBEntity(instance_id=instance.id, entity_type="Country", name="Uganda")
    session.add_all([subject, kenya, uganda])
    session.flush()
    for target, doc in ((kenya, "kbd_a"), (uganda, "kbd_b")):
        session.add(
            KBRelationship(
                instance_id=instance.id,
                subject_id=subject.id,
                predicate="locatedIn",
                object_id=target.id,
                properties={},
                provenance={"documents": [doc]},
                confidence=0.8,
            )
        )
    session.commit()
    candidates = service.find_relationship_contradictions(session, instance)
    assert len(candidates) == 1
    assert candidates[0]["property"] == "locatedIn"
    assert candidates[0]["basis"] == "single_valued_relation"
    assert {fact["value"] for fact in candidates[0]["facts"]} == {"Kenya", "Uganda"}


def test_ontology_terms_materialise_with_ancestors(db):
    from app.models.sql.kb import KBOntologyTerm
    from app.services.kb import ontology_terms

    session, instance = db
    document = {
        "entity_types": [
            {"name": "Entity", "properties": []},
            {"name": "Place", "parent": "Entity", "properties": []},
            {
                "name": "Country",
                "parent": "Place",
                "properties": [{"name": "iso3", "datatype": "string"}],
            },
        ],
        "relationships": [
            {"name": "locatedIn", "from": "Place", "to": "Country", "cardinality": "many-to-one"}
        ],
        "global_properties": [{"name": "createdAt"}],
    }
    count = ontology_terms.materialize_ontology_terms(session, instance.id, 1, document)
    session.commit()
    assert count >= 5
    country = (
        session.query(KBOntologyTerm)
        .filter_by(instance_id=instance.id, ontology_version=1, kind="entity_type", name="Country")
        .one()
    )
    assert country.parent == "Place"
    assert country.ancestors == ["Place", "Entity"]
    relation = (
        session.query(KBOntologyTerm)
        .filter_by(instance_id=instance.id, ontology_version=1, kind="relationship", name="locatedIn")
        .one()
    )
    assert relation.payload["cardinality"] == "many-to-one"


def test_pdf_table_helpers_reconstruct_rows_and_ignore_bullets():
    from app.services.kb import markdown

    rows = [
        [(33.5, "Ag.1"), (78.6, "Number of people receiving inputs"), (470.0, "Output")],
        [(33.5, "Ag.2"), (78.6, "Number of animals vaccinated"), (470.0, "Output")],
    ]
    anchors = markdown._cluster_columns(rows)
    md = markdown._table_markdown(rows, anchors)
    assert "| Ag.1 | Number of people receiving inputs | Output |" in md
    assert "| Ag.2 | Number of animals vaccinated | Output |" in md
    assert markdown._is_list_group([(46.0, "•"), (64.0, "Outcome indicators measure changes")])
    assert not markdown._is_list_group(rows[0])
