"""Ontology identity keys: stable ids and key-based entity merge.

``ontology-anything`` matches records by declared keys (OWL ``owl:hasKey``) and
derives ids from them, so the same real-world thing described in two documents
gets one node even when the title differs. These tests cover the ontology
parsing/export of keys and both entity resolvers (bulk indexing and the
single-entity path).
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services.kb import ontology as onto


KEY_TTL = '''@prefix : <https://example.org/keys#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<https://example.org/keys> a owl:Ontology ; rdfs:label "Keyed" ; owl:versionInfo "1.0" .

:Source a owl:Class ;
  rdfs:label "Source" ;
  rdfs:comment "A record source." ;
  owl:hasKey ( :sourceCode ) .

:recordId a owl:DatatypeProperty ;
  rdfs:domain :Source ; rdfs:range xsd:string ; rdfs:label "record id" .

:sourceCode a owl:DatatypeProperty ;
  rdfs:domain :Source ; rdfs:range xsd:string ; rdfs:label "source code" .
'''


def test_owl_hasKey_parses_exports_and_round_trips():
    report = onto.validate_ttl(KEY_TTL, filename="keys.ttl")
    assert report["valid"] is True, report["errors"]
    document = report["document"]
    source = next(t for t in document["entity_types"] if t["name"] == "Source")
    assert source["keys"] == ["sourceCode"]

    ttl = onto.to_turtle(document)
    assert "owl:hasKey ( :sourceCode )" in ttl
    reparsed = onto.parse_turtle(ttl)
    source_again = next(t for t in reparsed["entity_types"] if t["name"] == "Source")
    assert source_again["keys"] == ["sourceCode"]


def test_keys_annotation_accepts_a_string_list_and_composite_keys():
    ttl = '''@prefix : <https://example.org/keys#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<https://example.org/keys> a owl:Ontology ; rdfs:label "Composite" ; owl:versionInfo "1.0" .
:Order a owl:Class ; rdfs:label "Order" ; :keys "orderId, countryCode" .
:orderId a owl:DatatypeProperty ; rdfs:domain :Order ; rdfs:range xsd:string ; rdfs:label "order id" .
:countryCode a owl:DatatypeProperty ; rdfs:domain :Order ; rdfs:range xsd:string ; rdfs:label "country code" .
'''
    document = onto.validate_ttl(ttl)["document"]
    order = next(t for t in document["entity_types"] if t["name"] == "Order")
    assert order["keys"] == ["orderId", "countryCode"]
    assert "owl:hasKey ( :orderId :countryCode )" in onto.to_turtle(document)


def test_a_key_that_is_not_a_property_warns_rather_than_invalidates():
    ttl = '''@prefix : <https://example.org/keys#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<https://example.org/keys> a owl:Ontology ; rdfs:label "Bad key" ; owl:versionInfo "1.0" .
:Thing a owl:Class ; rdfs:label "Thing" ; owl:hasKey ( :missingProp ) .
:label a owl:DatatypeProperty ; rdfs:domain :Thing ; rdfs:label "label" .
'''
    report = onto.validate_ttl(ttl)
    assert report["valid"] is True
    assert any("identity key 'missingProp'" in warning for warning in report["warnings"])


def test_keys_for_type_includes_ancestor_keys():
    types = {
        "Entity": {"name": "Entity", "keys": ["entityId"]},
        "Country": {"name": "Country", "parent": "Entity", "keys": ["iso3"]},
        "Sub": {"name": "Sub", "parent": "Country"},
    }
    # Child's own key first, then inherited keys from its ancestors.
    assert onto.keys_for_type(types, "Sub") == ["iso3", "entityId"]
    assert onto.keys_for_type(types, "Missing") == []


def test_the_unhcr_ontology_declares_its_natural_keys():
    document = onto.load_authored_ontology()
    keys = {
        t["name"]: t.get("keys")
        for t in document["entity_types"]
        if t.get("keys")
    }
    assert keys["IATIActivity"] == ["hasIATIIdentifier"]
    assert keys["Organisation"] == ["orgRef"]
    assert keys["Country"] == ["iso3"]


KEYED_ONTOLOGY = {
    "entity_types": [
        {
            "name": "IATIActivity",
            "label": "IATI Activity",
            "parent": None,
            "keys": ["hasIATIIdentifier"],
            "properties": [
                {"name": "hasIATIIdentifier", "label": "IATI identifier", "datatype": "string"},
                {"name": "activityTitle", "label": "title", "datatype": "string"},
            ],
            "relationships": [],
        },
        {
            "name": "Country",
            "label": "Country",
            "parent": None,
            "keys": ["iso3"],
            "properties": [
                {"name": "iso3", "label": "ISO3", "datatype": "string"},
            ],
            "relationships": [],
        },
    ],
    "relationships": [],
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
    monkeypatch.setattr(service, "ontology_document", lambda db_, instance_id: KEYED_ONTOLOGY)
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


def _doc(db, instance, title, *, entities, triples=None, properties=None):
    from app.models.sql.kb import KBRegistryDocument

    doc = KBRegistryDocument(
        instance_id=instance.id,
        canonical_url=f"upload:{title}",
        content_hash=f"hash-{title}",
        title=title,
        content_type="application/json",
        status="ingested",
        content_text="Some text",
        crawl_metadata={
            "entities": entities,
            "triples": triples or [],
            "properties": properties or [],
            "extraction": {"method": "rules"},
        },
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc


def test_stable_id_is_deterministic_and_type_scoped():
    from app.services.kb import service

    a = service._stable_entity_id("IATIActivity", {"hasIATIIdentifier": "XM-DAC-1"})
    b = service._stable_entity_id("IATIActivity", {"hasIATIIdentifier": " xm-dac-1 "})
    c = service._stable_entity_id("Country", {"hasIATIIdentifier": "XM-DAC-1"})
    assert a == b
    assert a != c
    assert a.startswith("kbe_") and len(a) == 20


def test_two_documents_with_the_same_key_merge_into_one_entity(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    first = _doc(
        db,
        instance,
        "first",
        entities=[{"name": "Americas Regional Bureau", "entity_type": "IATIActivity"}],
        properties=[
            {
                "entity": "Americas Regional Bureau",
                "entity_type": "IATIActivity",
                "property": "hasIATIIdentifier",
                "value": "XM-DAC-41121-2025-AME-RB",
            }
        ],
    )
    second = _doc(
        db,
        instance,
        "second",
        entities=[{"name": "UNHCR Americas 2025", "entity_type": "IATIActivity"}],
        properties=[
            {
                "entity": "UNHCR Americas 2025",
                "entity_type": "IATIActivity",
                "property": "hasIATIIdentifier",
                "value": "XM-DAC-41121-2025-AME-RB",
            }
        ],
    )
    service.index_document(db, instance, first, actor="test")
    service.index_document(db, instance, second, actor="test")

    rows = db.query(KBEntity).filter(KBEntity.entity_type == "IATIActivity").all()
    assert len(rows) == 1
    entity = rows[0]
    assert entity.name == "Americas Regional Bureau"
    assert entity.id == service._stable_entity_id(
        "IATIActivity", {"hasIATIIdentifier": "XM-DAC-41121-2025-AME-RB"}
    )
    aliases = (entity.provenance or {}).get("aliases") or []
    assert "UNHCR Americas 2025" in aliases


def test_different_key_values_create_distinct_entities(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    first = _doc(
        db,
        instance,
        "one",
        entities=[{"name": "Activity One", "entity_type": "IATIActivity"}],
        properties=[{
            "entity": "Activity One", "entity_type": "IATIActivity",
            "property": "hasIATIIdentifier", "value": "ID-1",
        }],
    )
    second = _doc(
        db,
        instance,
        "two",
        entities=[{"name": "Activity Two", "entity_type": "IATIActivity"}],
        properties=[{
            "entity": "Activity Two", "entity_type": "IATIActivity",
            "property": "hasIATIIdentifier", "value": "ID-2",
        }],
    )
    service.index_document(db, instance, first, actor="test")
    service.index_document(db, instance, second, actor="test")
    assert db.query(KBEntity).filter(KBEntity.entity_type == "IATIActivity").count() == 2


def test_an_entity_without_a_key_value_still_resolves_by_name(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    first = _doc(
        db,
        instance,
        "one",
        entities=[{"name": "Nameless Activity", "entity_type": "IATIActivity"}],
    )
    service.index_document(db, instance, first, actor="test")
    entity = db.query(KBEntity).filter(KBEntity.entity_type == "IATIActivity").one()
    assert entity.name == "Nameless Activity"


def test_single_resolver_matches_by_key_across_names(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    first = service._resolve_entity(
        db,
        instance,
        "Kenya",
        "Country",
        provenance={"document_id": "d1"},
        confidence=0.9,
        actor="test",
        keys=["iso3"],
        key_values={"iso3": "KEN"},
    )
    db.flush()
    second = service._resolve_entity(
        db,
        instance,
        "Republic of Kenya",
        "Country",
        provenance={"document_id": "d2"},
        confidence=0.9,
        actor="test",
        keys=["iso3"],
        key_values={"iso3": "KEN"},
    )
    db.flush()
    assert first.id == second.id
    assert second.id == service._stable_entity_id("Country", {"iso3": "KEN"})
    assert db.query(KBEntity).filter(KBEntity.entity_type == "Country").count() == 1
    aliases = (second.provenance or {}).get("aliases") or []
    assert "Republic of Kenya" in aliases


def test_an_incomplete_key_does_not_merge(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    first = service._resolve_entity(
        db,
        instance,
        "Kenya",
        "Country",
        provenance={"document_id": "d1"},
        confidence=0.9,
        actor="test",
        keys=["iso3", "name"],
        key_values={"iso3": "KEN"},
    )
    db.flush()
    second = service._resolve_entity(
        db,
        instance,
        "Another Kenya",
        "Country",
        provenance={"document_id": "d2"},
        confidence=0.9,
        actor="test",
        keys=["iso3", "name"],
        key_values={"iso3": "KEN"},
    )
    db.flush()
    assert first.id != second.id
    assert db.query(KBEntity).filter(KBEntity.entity_type == "Country").count() == 2
