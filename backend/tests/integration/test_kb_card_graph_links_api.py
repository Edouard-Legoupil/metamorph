"""HTTP surface for multi-node cards and per-section graph links.

Creates a real instance database, a card and two graph nodes, then exercises
the graph-nodes and section-links endpoints through FastAPI.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")


@pytest.fixture()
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
    created: list[str] = []

    def make(name: str, **kwargs):
        instance = provisioning.create_instance(name, **kwargs)
        created.append(instance.id)
        return instance, instance_session

    yield make

    for instance_id in created:
        try:
            provisioning.delete_instance(instance_id, hard=True)
        except Exception:
            pass


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.main import app

    key = (settings.mcp_api_keys or ["changeme"])[0]
    return TestClient(app), {"X-API-Key": key}


def _fact(value):
    return {
        "value": value,
        "datatype": "string",
        "date": "2025-01-15",
        "source_document_id": "kbd_a",
        "source_title": "Doc A",
        "source_url": "https://example.org/a",
        "confidence": 0.8,
        "stale": False,
        "orphaned": False,
    }


def _seed_card(instance_session, instance_id):
    from app.models.sql.kb import KBEntity, KBWikiPage

    with instance_session(instance_id) as (local, db):
        kenya = KBEntity(
            instance_id=local.id,
            entity_type="Country",
            name="Kenya",
            properties={"iso3": [_fact("KEN")], "population": [_fact("55100586")]},
            provenance={"documents": ["kbd_a"]},
            status="proposed",
        )
        kakuma = KBEntity(
            instance_id=local.id,
            entity_type="Settlement",
            name="Kakuma",
            properties={"populationFigure": [_fact("285000")]},
            provenance={"documents": ["kbd_a"]},
            status="proposed",
        )
        db.add_all([kenya, kakuma])
        db.commit()
        db.refresh(kenya)
        db.refresh(kakuma)
        page = KBWikiPage(
            instance_id=local.id,
            entity_id=kenya.id,
            linked_entity_ids=[],
            entity_type="Country",
            title="Kenya card",
            status="draft",
            sections={
                "overview": {"name": "Overview", "content": "Old", "links": []},
                "population": {"name": "Population", "content": "Old", "links": []},
            },
            user_edited_sections=[],
            source_document_ids=[],
            ontology_version=1,
            version=1,
        )
        db.add(page)
        db.commit()
        db.refresh(page)
        return page.id, kenya.id, kakuma.id


def test_section_links_and_graph_nodes_over_http(env, client):
    http, headers = client
    instance, instance_session = env(
        f"Graph links {uuid.uuid4().hex[:6]}", ontology_preset="core", actor="test"
    )
    page_id, kenya_id, kakuma_id = _seed_card(instance_session, instance.id)

    base = f"/api/v1/kb/instances/{instance.id}/pages/{page_id}"

    graph = http.get(f"{base}/graph-nodes", headers=headers)
    assert graph.status_code == 200
    assert [n["name"] for n in graph.json()["nodes"]] == ["Kenya"]

    added = http.put(
        f"{base}/graph-nodes",
        json={"entity_ids": [kakuma_id]},
        headers=headers,
    )
    assert added.status_code == 200, added.text
    page = added.json()["page"]
    assert [n["name"] for n in page["graph_nodes"]] == ["Kenya", "Kakuma"]
    assert page["linked_entity_ids"] == [kakuma_id]

    linked = http.put(
        f"{base}/sections/population/links",
        json={"links": [{"entity_id": kakuma_id, "property": "populationFigure"}]},
        headers=headers,
    )
    assert linked.status_code == 200, linked.text
    section = linked.json()["page"]["sections"]["population"]
    assert section["links"] == [
        {
            "entity_id": kakuma_id,
            "property": "populationFigure",
            "entity_name": "Kakuma",
            "entity_type": "Settlement",
            "exists": True,
        }
    ]
    # GET page returns the resolved links and nodes too.
    fetch = http.get(base, headers=headers).json()
    assert fetch["sections"]["population"]["links"][0]["entity_name"] == "Kakuma"
    assert [n["name"] for n in fetch["graph_nodes"]] == ["Kenya", "Kakuma"]

    # Invalid property -> 400 with the reason.
    bad = http.put(
        f"{base}/sections/population/links",
        json={"links": [{"entity_id": kakuma_id, "property": "notAField"}]},
        headers=headers,
    )
    assert bad.status_code == 400
    assert "not declared" in bad.json()["detail"]

    # Invalid node -> 400.
    bad_node = http.put(
        f"{base}/sections/population/links",
        json={"links": [{"entity_id": "kbe_missing", "property": None}]},
        headers=headers,
    )
    assert bad_node.status_code == 400
