"""Two documents, one fact, two values: the queue must show the disagreement.

The regression this file guards is the one the live corpus exhibited: 3,517
documents, 37,193 recorded facts, and not a single contradiction, because every
fact was undated and detection required two *equal, non-null* dates. The
detector was not wrong about the facts it compared; it never compared any.

The path exercised here is the real one — documents are ingested, extracted and
indexed, then a suggestion scan runs. Nothing is fabricated at the graph layer,
so a break anywhere between extraction and the queue is caught.

Skipped when ``KB_TEST_DATABASE_URL`` is unset.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")


@pytest.fixture()
def instance_env():
    """A fresh instance per test: these tests assert on the whole graph."""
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
    name = f"Contradiction scan {uuid.uuid4().hex[:8]}"
    instance = provisioning.create_instance(
        name, "contradiction integration test", ontology_preset="unhcr"
    )
    yield instance, instance_session
    try:
        provisioning.delete_instance(instance.id, hard=True)
    except Exception:
        pass


def _ingest(db, instance, title, url, text):
    from app.services.kb import service

    doc = service.upsert_candidate(
        db,
        instance,
        None,
        {
            "title": title,
            "canonical_url": url,
            "content_text": text,
            "content_type": "text/html",
            "status": "validated",
        },
        actor="test",
    )
    service.ingest_and_index_document(db, instance, doc.id, actor="test")
    return doc


def test_two_documents_disagreeing_produce_a_contradiction(instance_env):
    instance, instance_session = instance_env
    from app.models.sql.kb import KBEntity, KBSuggestion
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        _ingest(
            db,
            local,
            "Kakuma settlement profile",
            "https://example.org/kakuma-a",
            "# Settlement: Kakuma\n\nPopulation Figure: 285,000\n",
        )
        _ingest(
            db,
            local,
            "Kakuma settlement survey",
            "https://example.org/kakuma-b",
            "# Settlement: Kakuma\n\nPopulation Figure: 310,000\n",
        )

        entity = (
            db.query(KBEntity)
            .filter(KBEntity.instance_id == local.id, KBEntity.name == "Kakuma")
            .one()
        )
        facts = (entity.properties or {}).get("populationFigure") or []
        assert len(facts) == 2, f"both documents must contribute a value, got {facts}"
        assert {str(fact.get("value")) for fact in facts} == {"285,000", "310,000"}

        candidates, suppressed = service.find_fact_contradictions(db, local)
        assert candidates, f"expected the disagreement, suppressed={suppressed}"
        assert candidates[0]["entity"].id == entity.id
        assert candidates[0]["property"] == "populationFigure"
        assert candidates[0]["basis"] == "undated"

        created = service.generate_suggestions(db, local, actor="test")
        assert any(item["type"] == "contradiction" for item in created), created

        rows = (
            db.query(KBSuggestion)
            .filter(
                KBSuggestion.instance_id == local.id,
                KBSuggestion.suggestion_type == "contradiction",
            )
            .all()
        )
        assert len(rows) == 1
        suggestion = service.list_suggestions(
            db, local.id, suggestion_type="contradiction"
        )[0]
        payload = suggestion["payload"]
        assert payload["property"] == "populationFigure"
        assert payload["basis"] == "undated"
        assert sorted(str(value) for value in payload["options"]) == ["285,000", "310,000"]
        assert suggestion["confidence"] == pytest.approx(0.7)

        # The reviewer is told why this is uncertain, and what accepting does.
        reasoning = suggestion["reasoning"]
        date_check = next(
            check for check in reasoning["checks"] if check["label"] == "Same fact date"
        )
        assert "unknown" in date_check["value"]
        assert reasoning["caveats"], "an undated disagreement must carry a caveat"
        assert "arbitrat" in reasoning["impact"].lower()

        # A second scan must not queue the same pair again.
        service.generate_suggestions(db, local, actor="test")
        assert (
            db.query(KBSuggestion)
            .filter(
                KBSuggestion.instance_id == local.id,
                KBSuggestion.suggestion_type == "contradiction",
            )
            .count()
            == 1
        )


def test_one_document_disagreeing_with_itself_stays_out_of_the_queue(instance_env):
    instance, instance_session = instance_env
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        # Two rows for one settlement in one table: the same source states two
        # values. That is an extraction or reconciliation defect, not a source
        # disagreement, and it must not be handed to a curator as one.
        _ingest(
            db,
            local,
            "Kakuma settlement profile (revised)",
            "https://example.org/kakuma-revised",
            "# Settlement: Kakuma\n\n| Name | Population Figure |\n|---|---|\n"
            "| Kakuma | 285,000 |\n| Kakuma | 310,000 |\n",
        )

        entity = (
            db.query(KBEntity)
            .filter(KBEntity.instance_id == local.id, KBEntity.name == "Kakuma")
            .one()
        )
        facts = (entity.properties or {}).get("populationFigure") or []
        assert len(facts) >= 2, facts

        candidates, suppressed = service.find_fact_contradictions(db, local)
        assert candidates == []
        assert suppressed["single_source"] >= 1

        created = service.generate_suggestions(db, local, actor="test")
        assert not any(item["type"] == "contradiction" for item in created), created
