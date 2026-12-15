"""The guided template-draft endpoint, end to end on a real instance database.

A model is stubbed (it is not part of the contract under test): what is tested is
that the endpoint grounds the prompt in the instance's ontology and corpus,
returns a normalised draft with its compliance report, creates nothing on its
own, and that the draft can then be created through the normal template path.
"""

from __future__ import annotations

import json
import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")

DRAFT_REPLY = {
    "thinking": "A Country card should establish the country's identity and profile first.",
    "name": "Country Profile Card",
    "description": "What the corpus says about a country.",
    "sections": [
        {
            "key": "overview",
            "name": "Overview",
            "word_limit": 300,
            "instructions": (
                "Summarise the country's identity in two paragraphs and cite the evidence "
                "documents. Avoid repeating every extracted property verbatim."
            ),
            "fields": ["iso3", "notAField"],
            "graph_sources": ["entity properties"],
            "curation_note": "Check the figures against the latest source.",
            "live": False,
        }
    ],
    "eligibility": {"min_documents": 1, "required_any_properties": ["iso3"]},
}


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

    init_db()
    created: list[str] = []

    def make(name: str, **kwargs):
        instance = provisioning.create_instance(name, **kwargs)
        created.append(instance.id)
        return instance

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


def test_the_draft_endpoint_returns_a_draft_and_creates_nothing(env, client, monkeypatch):
    from app.services.kb import design_assistant

    http, headers = client
    instance = env(f"Draft {uuid.uuid4().hex[:6]}", ontology_preset="core", actor="test")

    captured = {}

    class Reply:
        text = json.dumps(DRAFT_REPLY)
        model = "test-model"

    def fake_chat(messages, **kwargs):
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return Reply()

    monkeypatch.setattr(design_assistant.llm, "chat", fake_chat)

    response = http.post(
        f"/api/v1/kb/instances/{instance.id}/templates/draft",
        json={"entity_type": "Country", "brief": "A profile for analysts"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ready"
    assert body["thinking"].startswith("A Country card")
    assert body["draft"]["name"] == "Country Profile Card"
    assert body["draft"]["sections"][0]["fields"] == ["iso3"]
    assert body["compliance"]["valid"] is True

    prompt = captured["messages"][1]["content"]
    assert "A profile for analysts" in prompt
    assert "iso3" in prompt
    # Existing templates (generated for the core preset) are included as context.
    assert "EXISTING TEMPLATES" in prompt

    # Drafting never writes a template.
    listed = http.get(f"/api/v1/kb/instances/{instance.id}/templates", headers=headers)
    assert len(listed.json()["templates"]) == 8  # core preset's curated templates


def test_a_draft_can_then_be_created_as_a_template(env, client, monkeypatch):
    from app.services.kb import design_assistant

    http, headers = client
    instance = env(f"Draft create {uuid.uuid4().hex[:6]}", ontology_preset="core", actor="test")

    class Reply:
        text = json.dumps(DRAFT_REPLY)
        model = "test-model"

    monkeypatch.setattr(design_assistant.llm, "chat", lambda *a, **k: Reply())

    drafted = http.post(
        f"/api/v1/kb/instances/{instance.id}/templates/draft",
        json={"entity_type": "Country"},
        headers=headers,
    ).json()

    created = http.post(
        f"/api/v1/kb/instances/{instance.id}/templates",
        json={**drafted["draft"], "eligibility": drafted["draft"]["eligibility"]},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    template = created.json()["template"]
    assert template["name"] == "Country Profile Card"
    assert template["eligibility"] == {"min_documents": 1, "required_any_properties": ["iso3"]}
    assert template["sections"][0]["fields"] == ["iso3"]


def test_a_blank_instance_cannot_draft_a_template(env, client):
    http, headers = client
    instance = env(f"Blank draft {uuid.uuid4().hex[:6]}", ontology_preset="empty", actor="test")

    response = http.post(
        f"/api/v1/kb/instances/{instance.id}/templates/draft",
        json={"entity_type": "Country"},
        headers=headers,
    )
    assert response.status_code == 400
    assert "no ontology" in response.json()["detail"].lower()


def test_an_unknown_entity_type_is_a_400(env, client, monkeypatch):
    from app.services.kb import design_assistant

    http, headers = client
    instance = env(f"Draft bad type {uuid.uuid4().hex[:6]}", ontology_preset="core", actor="test")
    monkeypatch.setattr(design_assistant.llm, "chat", lambda *a, **k: None)

    response = http.post(
        f"/api/v1/kb/instances/{instance.id}/templates/draft",
        json={"entity_type": "Spaceship"},
        headers=headers,
    )
    assert response.status_code == 400
    assert "not in this ontology" in response.json()["detail"]
