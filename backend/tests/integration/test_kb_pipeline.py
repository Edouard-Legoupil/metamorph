"""End-to-end pipeline test: crawl-shaped candidate → ingest → extract → index.

This is the regression test for the defect that motivated
``app/services/kb/extraction.py``: before it, an ingested document indexed to
zero entities because nothing ever wrote ``crawl_metadata["triples"]``.

The test provisions a real instance database, so it is skipped unless
``KB_TEST_DATABASE_URL`` points at a PostgreSQL with pgvector and a role that may
CREATE DATABASE. CI sets it; a developer can set it to any scratch instance.

    KB_TEST_DATABASE_URL=postgresql+psycopg2://user:pw@127.0.0.1:5432/postgres \
        python -m pytest tests/integration/test_kb_pipeline.py
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")


@pytest.fixture(scope="module")
def instance_env():
    """A provisioned KB instance in a scratch database, torn down afterwards."""
    if not BASE_URL:
        pytest.skip("KB_TEST_DATABASE_URL not set")

    os.environ["DATABASE_URL"] = BASE_URL
    os.environ.setdefault("KB_INSTANCES_DIR", "/tmp/kb-test-instances")
    os.environ.setdefault("KB_DISCOVERY_SCHEDULER", "off")
    os.environ.setdefault("KB_EXTRACTION_MODE", "rules")

    # Import after the environment is set: settings and the engine read it at
    # import time.
    from app.database import init_db
    from app.services.kb import provisioning
    from app.services.kb.session import instance_session

    init_db()
    name = f"Pipeline test {uuid.uuid4().hex[:8]}"
    # This fixture's documents are UNHCR-shaped (Country/ISO3, Settlement/
    # Population Figure, a Donor funding a Project), so it pins the UNHCR
    # vocabulary. The default preset is deliberately a smaller general one, and a
    # domain test should say which vocabulary it is testing rather than depending
    # on whichever preset happens to be the default.
    instance = provisioning.create_instance(
        name, "integration test instance", ontology_preset="unhcr"
    )
    yield instance, instance_session
    try:
        provisioning.delete_instance(instance.id, hard=True)
    except Exception:
        pass


def test_ingest_extract_index_produces_graph_facts(instance_env):
    instance, instance_session = instance_env
    from app.models.sql.kb import KBEntity, KBRegistryDocument, KBRelationship
    from app.services.kb import service

    # The fixture uses properties the authored UNHCR ontology actually
    # declares: Country.iso3, Settlement.populationFigure, Donor.funds→Project.
    text = """
# Country: Kenya

Kenya is a country in East Africa.

| Name | ISO3 |
|---|---|
| Kenya | KEN |
| Uganda | UGA |

# Settlement: Kakuma

| Name | Population Figure |
|---|---|
| Kakuma | 285,000 |

## Donor: ECHO

Donor Code: ECHO-2024

ECHO funds the Kenya operation.
"""

    with instance_session(instance.id) as (local, db):
        site = None
        doc = service.upsert_candidate(
            db,
            local,
            site,
            {
                "title": "Kenya profile",
                "canonical_url": "https://example.org/kenya",
                "content_text": text,
                "content_type": "text/html",
                "status": "validated",
            },
            actor="test",
        )
        document_id = doc.id

        ingested = service.ingest_and_index_document(
            db, local, document_id, actor="test"
        )

        # Ingestion now reports what extraction produced.
        assert ingested["ingestion"]["status"] == "ingested"
        assert ingested["ingestion"]["extraction"], "ingestion must carry extraction"
        stats = ingested["ingestion"]["extraction"]["stats"]
        assert stats["entities"] >= 3
        assert stats["properties"] >= 3

        doc = db.get(KBRegistryDocument, document_id)
        assert doc.extraction_state == "extracted"
        assert (doc.crawl_metadata or {}).get("indexed") is True

        entities = (
            db.query(KBEntity).filter(KBEntity.instance_id == local.id).all()
        )
        relationships = (
            db.query(KBRelationship)
            .filter(KBRelationship.instance_id == local.id)
            .all()
        )
        assert entities, "a real document must create graph entities"
        # No prose relationship is expected here, and that is the policy rather
        # than a regression: a "X verb Y" pattern cannot tell a statement from a
        # sentence fragment (measured: 139 edges, about four true), so it is off
        # unless KB_EXTRACTION_PROSE_RELATIONS is set. The structured passes,
        # which this fixture exercises through its headings and tables, produce
        # entities and properties. The opt-in path has its own test in
        # tests/unit/test_kb_extraction.py.
        assert relationships == [], [
            (r.predicate, r.subject_id, r.object_id) for r in relationships
        ]

        names = {e.name for e in entities}
        assert "Kenya" in names, names
        kenya = next(e for e in entities if e.name == "Kenya")
        assert kenya.entity_type == "Country"
        assert kenya.properties.get("iso3"), kenya.properties

        kakuma = next(e for e in entities if e.name == "Kakuma")
        assert kakuma.entity_type == "Settlement"
        assert kakuma.properties.get("populationFigure"), kakuma.properties



def test_reextraction_is_versioned_and_idempotent(instance_env):
    instance, instance_session = instance_env
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        doc = service.upsert_candidate(
            db,
            local,
            None,
            {
                "title": "Kenya again",
                "canonical_url": "https://example.org/kenya-2",
                "content_text": "## Country: Kenya\n\nPopulation: 55,100,586\n",
                "status": "validated",
            },
            actor="test",
        )
        first = service.extract_document_record(db, local, doc, actor="test")
        assert first["version"] == 1
        db.refresh(doc)
        second = service.extract_document_record(
            db, local, doc, actor="test", force=True
        )
        assert second["version"] == 2
        # Re-extraction replaces rather than appends.
        assert len(doc.crawl_metadata["triples"]) == len(
            second["extraction"]["triples"]
        )


def test_extraction_skips_unvalidated_documents(instance_env):
    instance, instance_session = instance_env
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        doc = service.upsert_candidate(
            db,
            local,
            None,
            {
                "title": "Candidate only",
                "canonical_url": "https://example.org/candidate",
                "content_text": "## Country: Kenya\n",
                "status": "candidate",
            },
            actor="test",
        )
        with pytest.raises(ValueError):
            service.extract_document_record(db, local, doc, actor="test")


def test_a_failed_provisioning_does_not_burn_the_slug(instance_env):
    """A transient provisioning failure must be retryable under the same name.

    A stale instance database left behind by a deleted instance is the realistic
    trigger: provisioning refuses to adopt it (correctly), and the retry after the
    operator drops it must reuse the original slug rather than silently becoming
    "<name>-2", "-3", ...
    """
    instance, _ = instance_env
    from app.database import SessionLocal
    from app.models.sql.kb import KBInstance
    from app.services.kb import provisioning

    name = f"Retry {uuid.uuid4().hex[:6]}"
    slug = provisioning.slugify(name)

    control = SessionLocal()
    try:
        control.add(
            KBInstance(
                id=f"kbi_{uuid.uuid4().hex[:16]}",
                name=name,
                slug=slug,
                status="provisioning_failed",
                database_name=provisioning.database_name_for(slug),
            )
        )
        control.commit()
    finally:
        control.close()

    retried = provisioning.create_instance(name, "retry after failure")
    try:
        assert retried.slug == slug, "the retry must reuse the original slug"
        assert retried.status == "active"
    finally:
        provisioning.delete_instance(retried.id, hard=True)


def test_hard_delete_actually_drops_the_database(instance_env):
    """Regression: the engine was disposed after the DROP, so the drop failed
    on an active connection and the database leaked. A leaked database then
    collides with the next instance that reuses the slug.
    """
    instance, _ = instance_env
    from sqlalchemy import text

    from app.services.kb import provisioning
    from app.services.kb.session import instance_engine

    fresh = provisioning.create_instance(
        f"Drop {uuid.uuid4().hex[:6]}", "delete check"
    )
    name = fresh.database_name
    assert provisioning.database_exists(name)

    # Touch the instance engine the way a request would, so a pooled connection
    # exists at delete time.
    with instance_engine(name).connect() as conn:
        conn.execute(text("SELECT 1"))

    provisioning.delete_instance(fresh.id, hard=True)
    assert not provisioning.database_exists(name), "hard delete must drop the database"
