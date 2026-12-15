"""Provisioning a blank knowledge base and one created from an uploaded ontology.

These exercise the real provisioning path (a new PostgreSQL database, an MCP
spec file, the instance session) rather than a sqlite stand-in, because the
question is whether the creation endpoint's new options reach the instance that
actually gets provisioned.

Skipped when ``KB_TEST_DATABASE_URL`` is unset.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")

SMALL_TTL = """\
@prefix : <https://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

<https://example.org/onto> a owl:Ontology ;
  rdfs:label "Uploaded Ontology" .

:Country a owl:Class ;
  rdfs:label "Country" ;
  rdfs:comment "A country." .

:population a owl:DatatypeProperty ;
  rdfs:domain :Country ;
  rdfs:range xsd:integer ;
  rdfs:label "Population" .
"""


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


def test_a_blank_instance_is_created_with_no_ontology_or_templates(env):
    instance, instance_session = env(
        f"Blank {uuid.uuid4().hex[:6]}", ontology_preset="empty", actor="test"
    )

    from app.models.sql.kb import KBCardTemplate
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        latest = service.latest_ontology(db, local.id)
        assert latest is not None
        assert latest.version == 1
        assert latest.document["entity_types"] == []
        assert latest.document["preset"] == "empty"
        assert db.query(KBCardTemplate).filter_by(instance_id=local.id).count() == 0
        assert service.instance_preset(db, local) == "empty"


def test_an_instance_can_be_created_from_an_uploaded_ttl(env):
    instance, instance_session = env(
        f"Uploaded {uuid.uuid4().hex[:6]}",
        ontology_ttl=SMALL_TTL,
        actor="test",
    )

    from app.models.sql.kb import KBCardTemplate
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        latest = service.latest_ontology(db, local.id)
        assert latest.document["name"] == "Uploaded Ontology"
        assert latest.document["preset"] == "custom"
        assert [t["name"] for t in latest.document["entity_types"]] == ["Country"]
        # No templates unless asked for them: the creation dialog's checkbox.
        assert db.query(KBCardTemplate).filter_by(instance_id=local.id).count() == 0
        assert service.instance_preset(db, local) == "custom"


def test_an_uploaded_ttl_generates_templates_only_when_requested(env):
    instance, instance_session = env(
        f"Uploaded templates {uuid.uuid4().hex[:6]}",
        ontology_ttl=SMALL_TTL,
        generate_templates=True,
        actor="test",
    )

    from app.models.sql.kb import KBCardTemplate

    with instance_session(instance.id) as (local, db):
        templates = db.query(KBCardTemplate).filter_by(instance_id=local.id).all()
        assert [t.entity_type for t in templates] == ["Country"]


def test_an_invalid_ttl_creates_nothing(env):
    from app.services.kb import provisioning

    before = len(provisioning.list_instances(include_archived=True))
    with pytest.raises(ValueError, match="not valid"):
        provisioning.create_instance(
            f"Bad {uuid.uuid4().hex[:6]}",
            ontology_ttl="this is not turtle",
            actor="test",
        )
    after = len(provisioning.list_instances(include_archived=True))
    assert after == before, "no instance row may be left behind by a refused upload"


def test_the_ontology_export_endpoint_returns_a_turtle_file(env):
    """GET .../ontology/export.ttl downloads a valid, re-importable ontology."""
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.main import app
    from app.services.kb import ontology as onto

    instance, _session = env(
        f"Export {uuid.uuid4().hex[:6]}", ontology_preset="core", actor="test"
    )
    key = (settings.mcp_api_keys or ["changeme"])[0]
    client = TestClient(app)
    response = client.get(
        f"/api/v1/kb/instances/{instance.id}/ontology/export.ttl",
        headers={"X-API-Key": key},
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/turtle")
    disposition = response.headers["content-disposition"]
    assert "attachment" in disposition
    assert f"{instance.slug}-ontology-v1.ttl" in disposition

    report = onto.validate_ttl(response.text)
    assert report["valid"] is True, report["errors"]
    assert report["summary"]["name"] == "Metamorph Core Knowledge Ontology"
    assert report["stats"]["entity_types"] == 24
