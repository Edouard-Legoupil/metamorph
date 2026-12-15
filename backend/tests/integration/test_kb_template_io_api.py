"""HTTP transfer of knowledge-card definitions (YAML export / import).

Provisions a real instance, exports the seeded templates as YAML, validates a
definition through the dry-run import, then imports it and reads it back.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")

TEMPLATE_YAML = """\
kind: metamorph.card-template
apiVersion: metamorph/v1
template:
  entity_type: Country
  card_code: KC-COUNTRY
  name: Country Profile Card
  description: |
    A concise profile of a country, written for proposal writers.
  sections:
    - key: overview
      name: Overview
      word_limit: 300
      instructions: |
        Summarise the country's identity in two paragraphs. Cite the evidence
        documents for every figure and avoid repeating the whole property table.
      graph_sources:
        - entity properties
      fields:
        - iso3
        - population
      curation_note: Check the figures against the latest source.
      live: false
  eligibility:
    min_documents: 1
    required_any_properties:
      - iso3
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
    from app.services.kb import provisioning, service
    from app.services.kb.session import instance_session

    init_db()
    name = f"Template IO {uuid.uuid4().hex[:6]}"
    instance = provisioning.create_instance(
        name, "template io test", ontology_preset="core", actor="test"
    )
    yield instance, instance_session, service
    try:
        provisioning.delete_instance(instance.id, hard=True)
    except Exception:
        pass


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.main import app

    key = (settings.mcp_api_keys or ["changeme"])[0]
    return TestClient(app), {"X-API-Key": key}


def _seeded_templates(instance_session, service, instance_id):
    with instance_session(instance_id) as (local, db):
        return service.list_templates(db, local.id)


def test_export_and_import_a_template_definition_over_http(env, client):
    instance, instance_session, service = env
    http, headers = client
    seeded = _seeded_templates(instance_session, service, instance.id)
    assert seeded, "the core preset seeds card templates"

    base = f"/api/v1/kb/instances/{instance.id}"

    # Export every template as one YAML file.
    bundle = http.get(f"{base}/templates/export.yaml", headers=headers)
    assert bundle.status_code == 200, bundle.text
    assert bundle.headers["content-type"].startswith("application/yaml")
    assert "attachment" in bundle.headers["content-disposition"]
    assert f"{instance.slug}-card-templates.yaml" in bundle.headers["content-disposition"]
    assert "kind: metamorph.card-template-list" in bundle.text
    assert "templates:" in bundle.text

    # Export one template as a single YAML definition.
    single = http.get(
        f"{base}/templates/{seeded[0]['id']}/export.yaml", headers=headers
    )
    assert single.status_code == 200, single.text
    assert single.headers["content-type"].startswith("application/yaml")
    assert "kind: metamorph.card-template" in single.text
    assert seeded[0]["name"] in single.text

    # Dry-run: validate without creating anything.
    before = len(_seeded_templates(instance_session, service, instance.id))
    preview = http.post(
        f"{base}/templates/import",
        json={"yaml": TEMPLATE_YAML, "filename": "country.yaml", "dry_run": True},
        headers=headers,
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["valid"] is True, body
    assert body["created_count"] == 0
    assert len(body["templates"]) == 1
    assert body["templates"][0]["name"] == "Country Profile Card"
    assert body["templates"][0]["compliance"]["valid"] is True
    assert len(_seeded_templates(instance_session, service, instance.id)) == before

    # Real import creates the template.
    imported = http.post(
        f"{base}/templates/import",
        json={"yaml": TEMPLATE_YAML, "filename": "country.yaml", "dry_run": False},
        headers=headers,
    )
    assert imported.status_code == 200, imported.text
    result = imported.json()
    assert result["created_count"] == 1
    created = result["created"][0]
    assert created["card_code"] == "KC-COUNTRY"
    assert created["eligibility"] == {
        "min_documents": 1,
        "required_any_properties": ["iso3"],
    }
    assert created["sections"][0]["key"] == "overview"
    assert created["is_default"] is False

    after = _seeded_templates(instance_session, service, instance.id)
    assert len(after) == before + 1
    assert any(row["id"] == created["id"] for row in after)


def test_invalid_import_is_refused_with_the_reason(env, client):
    instance, _instance_session, _service = env
    http, headers = client
    base = f"/api/v1/kb/instances/{instance.id}"

    broken = "kind: metamorph.card-template\ntemplate:\n  entity_type: Country\n  sections: [unclosed"
    # Dry-run reports the parse error as a 200 preview response.
    preview = http.post(
        f"{base}/templates/import",
        json={"yaml": broken, "dry_run": True},
        headers=headers,
    )
    assert preview.status_code == 200
    assert preview.json()["valid"] is False
    assert preview.json()["errors"]

    # A real import is a 400 with the reason.
    failed = http.post(
        f"{base}/templates/import",
        json={"yaml": broken, "dry_run": False},
        headers=headers,
    )
    assert failed.status_code == 400
    assert "YAML" in failed.json()["detail"]


def test_unknown_template_export_is_404(env, client):
    instance, _instance_session, _service = env
    http, headers = client
    missing = http.get(
        f"/api/v1/kb/instances/{instance.id}/templates/kbt_missing/export.yaml",
        headers=headers,
    )
    assert missing.status_code == 404
