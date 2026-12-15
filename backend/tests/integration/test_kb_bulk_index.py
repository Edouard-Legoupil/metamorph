"""Bulk graph indexing against PostgreSQL.

Proves the batched write path works on PostgreSQL (tuple-IN edge lookup, Core
batched inserts into kb_entities/kb_relationships/kb_facts/kb_entity_mentions)
for a record-shaped document with many nodes and facts.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")


@pytest.fixture(scope="module")
def env():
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
    name = f"Bulk index {uuid.uuid4().hex[:8]}"
    instance = provisioning.create_instance(
        name, "bulk index integration test", ontology_preset="unhcr"
    )
    yield instance, instance_session
    try:
        provisioning.delete_instance(instance.id, hard=True)
    except Exception:
        pass


def _label(index: int) -> str:
    return "Q" + chr(65 + (index // 26) % 26) + chr(65 + index % 26)


def test_bulk_index_writes_nodes_edges_facts_and_mentions_on_postgresql(env):
    from app.models.sql.kb import (
        KBEntity,
        KBEntityMention,
        KBFact,
        KBRegistryDocument,
        KBRelationship,
    )
    from app.services.kb import service

    instance, instance_session = env
    count = 80
    countries = [f"Kenya {_label(i)}" for i in range(count)]
    settlements = [f"Kakuma {_label(i)}" for i in range(count)]
    entities = [
        {"name": name, "entity_type": "Country", "confidence": 0.8} for name in countries
    ] + [
        {"name": name, "entity_type": "Settlement", "confidence": 0.8}
        for name in settlements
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
    for index, settlement in enumerate(settlements):
        properties.append(
            {
                "entity": settlement,
                "entity_type": "Settlement",
                "property": "populationFigure",
                "value": str(1000 + index),
                "datatype": "integer",
                "fact_date": None,
                "confidence": 0.8,
            }
        )
    text = " ".join(countries + settlements)

    with instance_session(instance.id) as (local, db):
        doc = KBRegistryDocument(
            instance_id=local.id,
            canonical_url="upload:bulk-integration",
            content_hash="hash-bulk-integration",
            title="Bulk integration record",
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
        # Mention recording looks for chunks; create a source text for them.
        result = service.index_document(db, local, doc, actor="test")

        assert result["entities"] == len(entities) + len(triples)
        # The UNHCR ontology declares an inverse for locatedIn, so the batched
        # writer materialises the reverse edge too; every original triple is
        # present and the count in the result matches the rows written.
        assert result["relationships"] >= len(triples)
        assert db.query(KBEntity).count() == len(entities)
        assert db.query(KBRelationship).count() == result["relationships"]
        assert (
            db.query(KBRelationship)
            .filter(KBRelationship.predicate == "locatedIn")
            .count()
            == len(triples)
        )
        assert db.query(KBFact).count() == len(properties)
        assert db.query(KBEntityMention).count() == len(entities)

        # A second document reusing some triples exercises the existing-edge
        # lookup (tuple IN) and provenance merge: existing edges are reused,
        # only genuinely new edges count as created, and the shared edge records
        # both source documents.
        countries2 = ["Kenya QZZ"] + countries[:10]
        settlements2 = ["Kakuma QZZ"] + settlements[:10]
        entities2 = [
            {"name": name, "entity_type": "Country", "confidence": 0.8}
            for name in countries2
        ] + [
            {"name": name, "entity_type": "Settlement", "confidence": 0.8}
            for name in settlements2
        ]
        triples2 = [
            {
                "subject": settlement,
                "subject_type": "Settlement",
                "predicate": "locatedIn",
                "object": country,
                "object_type": "Country",
                "confidence": 0.8,
            }
            for settlement, country in zip(settlements2, countries2)
        ]
        doc2 = KBRegistryDocument(
            instance_id=local.id,
            canonical_url="upload:bulk-integration-2",
            content_hash="hash-bulk-integration-2",
            title="Bulk integration record 2",
            content_type="application/json",
            status="ingested",
            crawl_metadata={
                "entities": entities2,
                "triples": triples2,
                "properties": [],
                "extraction": {"method": "rules+xml"},
            },
            content_text=" ".join(countries2 + settlements2),
        )
        db.add(doc2)
        db.commit()
        db.refresh(doc2)
        result2 = service.index_document(db, local, doc2, actor="test")
        # 1 new locatedIn + its materialised inverse (unhcr ontology) = 2.
        assert result2["relationships"] >= 1
        assert db.query(KBRelationship).filter(KBRelationship.predicate == "locatedIn").count() == 81
        shared = (
            db.query(KBRelationship)
            .filter(
                KBRelationship.predicate == "locatedIn",
                KBRelationship.subject_id.in_(
                    [
                        row.id
                        for row in db.query(KBEntity)
                        .filter(KBEntity.name == settlements[0])
                        .all()
                    ]
                ),
            )
            .one()
        )
        assert set((shared.provenance or {}).get("documents") or []) >= {doc.id, doc2.id}
        assert db.query(KBEntityMention).count() == len(entities) + len(entities2)
