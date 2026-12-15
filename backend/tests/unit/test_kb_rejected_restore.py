"""Restoring rejected extraction candidates.

Validation rejects candidates by heuristic. A curator who decides a rejection
was wrong can restore it: the candidate moves from `rejected` to the accepted
facts, enters the graph, and an override on the document keeps it accepted on
re-extraction and re-ingestion.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


ONTOLOGY = {
    "entity_types": [
        {"name": "Country", "label": "Country", "properties": []},
        {
            "name": "Sector",
            "label": "Sector",
            "properties": [
                {"name": "sectorCode", "label": "sector code", "datatype": "string"},
            ],
        },
        {"name": "Organisation", "label": "Organisation", "properties": []},
    ],
    "relationships": [
        {"name": "locatedIn", "from": "Country", "to": "Country", "cardinality": "many-to-many"},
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


def _doc(db, instance):
    from app.models.sql.kb import KBRegistryDocument

    rejected = [
        {
            "kind": "entity",
            "name": "Protection",
            "entity_type": "Sector",
            "reason": "a generic word is not an entity name",
            "candidate": {"name": "Protection", "entity_type": "Sector", "confidence": 0.85},
        },
        {
            "kind": "property",
            "name": "Protection.sectorCode",
            "entity_type": "Sector",
            "reason": "a generic word is not an entity name",
            "candidate": {
                "entity": "Protection",
                "entity_type": "Sector",
                "property": "sectorCode",
                "value": "72010",
                "datatype": "string",
                "fact_date": None,
                "confidence": 0.85,
            },
        },
        {
            "kind": "triple",
            "name": "Kenya → East Africa",
            "reason": "an operand is not an entity this document establishes",
            "candidate": {
                "subject": "Kenya",
                "subject_type": "Country",
                "predicate": "locatedIn",
                "object": "East Africa",
                "object_type": "Country",
                "confidence": 0.85,
            },
        },
    ]
    doc = KBRegistryDocument(
        instance_id=instance.id,
        canonical_url="upload:doc.pdf",
        content_hash="hash-doc",
        title="Doc",
        content_type="application/pdf",
        status="ingested",
        content_text="Some text",
        crawl_metadata={
            "entities": [],
            "triples": [],
            "properties": [],
            "extraction": {
                "method": "rules",
                "stats": {"entities": 0, "triples": 0, "properties": 0, "rejected": 3},
                "rejected": rejected,
                "entities": [],
                "triples": [],
                "properties": [],
            },
            "indexed": True,
        },
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc


def test_restoring_a_rejected_entity_creates_the_node_and_records_an_override(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    doc = _doc(db, instance)

    out = service.restore_rejected_candidate(db, instance, doc, 0, actor="curator")

    assert out["kind"] == "entity"
    assert out["name"] == "Protection"
    assert out["indexed"]["name"] == "Protection"
    entity = db.query(KBEntity).filter(KBEntity.name == "Protection").one()
    assert entity.entity_type == "Sector"

    meta = doc.crawl_metadata
    assert len(meta["extraction"]["rejected"]) == 2
    assert meta["extraction"]["rejected"][0]["kind"] == "property"
    assert meta["extraction"]["stats"]["entities"] == 1
    assert meta["extraction"]["stats"]["rejected"] == 2
    assert any(e["name"] == "Protection" for e in meta["entities"])
    assert any(e["name"] == "Protection" for e in meta["extraction"]["entities"])
    assert meta["restored_rejections"][0]["kind"] == "entity"
    assert meta["restored_rejections"][0]["reason"] == "a generic word is not an entity name"


def test_restoring_a_rejected_property_records_the_fact_on_the_entity(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    doc = _doc(db, instance)
    service.restore_rejected_candidate(db, instance, doc, 0, actor="curator")
    # After removing the entity rejection, the property rejection is index 0.
    out = service.restore_rejected_candidate(db, instance, doc, 0, actor="curator")

    assert out["kind"] == "property"
    entity = db.query(KBEntity).filter(KBEntity.name == "Protection").one()
    history = entity.properties.get("sectorCode") or []
    assert any(fact.get("value") == "72010" for fact in history)
    meta = doc.crawl_metadata
    assert meta["extraction"]["stats"]["properties"] == 1
    assert any(p["property"] == "sectorCode" for p in meta["properties"])


def test_restoring_a_rejected_triple_creates_nodes_and_the_edge(kb):
    from app.models.sql.kb import KBEntity, KBRelationship
    from app.services.kb import service

    db, instance = kb
    doc = _doc(db, instance)
    service.restore_rejected_candidate(db, instance, doc, 0, actor="curator")
    service.restore_rejected_candidate(db, instance, doc, 0, actor="curator")
    out = service.restore_rejected_candidate(db, instance, doc, 0, actor="curator")

    assert out["kind"] == "triple"
    subject = db.query(KBEntity).filter(KBEntity.name == "Kenya").one()
    obj = db.query(KBEntity).filter(KBEntity.name == "East Africa").one()
    edge = (
        db.query(KBRelationship)
        .filter(
            KBRelationship.subject_id == subject.id,
            KBRelationship.predicate == "locatedIn",
            KBRelationship.object_id == obj.id,
        )
        .one()
    )
    assert edge.instance_id == instance.id
    meta = doc.crawl_metadata
    assert meta["extraction"]["rejected"] == []
    assert meta["extraction"]["stats"]["triples"] == 1
    assert meta["extraction"]["stats"]["rejected"] == 0
    assert len(meta["restored_rejections"]) == 3


def test_a_rejection_without_a_candidate_refuses_a_non_entity_restore(kb):
    from app.models.sql.kb import KBRegistryDocument
    from app.services.kb import service

    db, instance = kb
    doc = _doc(db, instance)
    doc.crawl_metadata = {
        **doc.crawl_metadata,
        "extraction": {
            **doc.crawl_metadata["extraction"],
            "rejected": [
                {"kind": "triple", "name": "A → B", "reason": "old record"},
            ],
        },
    }
    db.commit()
    with pytest.raises(ValueError, match="Re-extract the document"):
        service.restore_rejected_candidate(db, instance, doc, 0, actor="curator")


def test_an_old_entity_rejection_without_candidate_is_still_restorable(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    doc = _doc(db, instance)
    doc.crawl_metadata = {
        **doc.crawl_metadata,
        "extraction": {
            **doc.crawl_metadata["extraction"],
            "rejected": [
                {
                    "kind": "entity",
                    "name": "Protection",
                    "entity_type": "Sector",
                    "reason": "a generic word is not an entity name",
                }
            ],
        },
    }
    db.commit()
    out = service.restore_rejected_candidate(db, instance, doc, 0, actor="curator")
    assert out["kind"] == "entity"
    assert db.query(KBEntity).filter(KBEntity.name == "Protection").one()


def test_restored_overrides_are_reapplied_to_fresh_extraction_results():
    from app.services.kb import service
    from app.services.kb.extraction import ExtractionResult

    result = ExtractionResult(method="rules")
    candidate = {"name": "Protection", "entity_type": "Sector", "confidence": 0.85}
    result.rejected = [
        {
            "kind": "entity",
            "name": "Protection",
            "entity_type": "Sector",
            "reason": "a generic word is not an entity name",
            "candidate": candidate,
        }
    ]
    meta = {
        "restored_rejections": [
            {"kind": "entity", "candidate": candidate, "reason": "wrongly rejected"}
        ]
    }
    service._apply_restored_rejections_to_result(result, meta)
    assert result.rejected == []
    assert any(e["name"] == "Protection" for e in result.entities)


def test_a_restored_candidate_survives_index_document_validation(kb):
    """index_document re-runs name validation; a restored override bypasses it."""
    from app.models.sql.kb import KBEntity, KBRegistryDocument
    from app.services.kb import service

    db, instance = kb
    candidate = {"name": "Protection", "entity_type": "Sector", "confidence": 0.85}
    triple = {
        "subject": "Kenya",
        "subject_type": "Country",
        "predicate": "locatedIn",
        "object": "East Africa",
        "object_type": "Country",
        "confidence": 0.85,
    }
    doc = KBRegistryDocument(
        instance_id=instance.id,
        canonical_url="upload:doc2.pdf",
        content_hash="hash-doc2",
        title="Doc 2",
        content_type="application/pdf",
        status="ingested",
        content_text="Some text",
        crawl_metadata={
            "entities": [candidate, {"name": "the deal", "entity_type": "Organisation"}],
            "triples": [triple, {
                "subject": "the deal",
                "subject_type": "Organisation",
                "predicate": "locatedIn",
                "object": "Kenya",
                "object_type": "Country",
            }],
            "properties": [],
            "extraction": {"method": "rules", "entities": [], "triples": [], "properties": []},
            "restored_rejections": [
                {
                    "kind": "entity",
                    "candidate": candidate,
                    "reason": "a generic word is not an entity name",
                }
            ],
            "indexed": False,
        },
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)

    out = service.index_document(db, instance, doc, actor="curator")
    assert out["skipped"] is False
    assert db.query(KBEntity).filter(KBEntity.name == "Protection").count() == 1


def test_restoring_several_candidates_in_one_call(kb):
    from app.models.sql.kb import KBEntity, KBRelationship
    from app.services.kb import service

    db, instance = kb
    doc = _doc(db, instance)
    out = service.restore_rejected_candidates(db, instance, doc, [2, 0, 1], actor="curator")
    assert out["count"] == 3
    assert [item["kind"] for item in out["restored"]] == ["entity", "property", "triple"]
    assert db.query(KBEntity).filter(KBEntity.name == "Protection").count() == 1
    assert db.query(KBRelationship).filter(KBRelationship.predicate == "locatedIn").count() == 1
    meta = doc.crawl_metadata
    assert meta["extraction"]["rejected"] == []
    assert len(meta["restored_rejections"]) == 3


def test_bulk_restore_validates_positions_before_changing_anything(kb):
    from app.services.kb import service

    db, instance = kb
    doc = _doc(db, instance)
    with pytest.raises(ValueError, match="out of range"):
        service.restore_rejected_candidates(db, instance, doc, [0, 99], actor="curator")
    assert len(doc.crawl_metadata["extraction"]["rejected"]) == 3
