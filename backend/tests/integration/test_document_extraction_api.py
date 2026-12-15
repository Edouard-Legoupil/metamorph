"""Per-document extraction parameters and the detailed extraction record.

A curator runs with the deployment defaults, opens a document's extraction
record, and -- if the yield is thin -- overrides parameters for that one
document and re-extracts. These tests pin the API contract for that loop: save
overrides, re-extract with them, re-index, and read back the detailed record
(triples, properties, coverage, per-chunk yields, history, graph registration).
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")

DOC_TEXT = (
    "## Country: Kenya\n\n"
    "| Name | ISO3 |\n|---|---|\n| Kenya | KEN |\n\n"
    "## Country: Uganda\n\n"
    "| Name | ISO3 |\n|---|---|\n| Uganda | UGA |\n"
)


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
    name = f"Extraction params {uuid.uuid4().hex[:6]}"
    instance = provisioning.create_instance(name, "extraction params test")
    with instance_session(instance.id) as (local, db):
        site = service.add_site(
            db, local, {"name": "Test reports", "url": "https://example.org/reports"}, actor="test"
        )
        doc = service.upsert_candidate(
            db,
            local,
            db.get(service.KBReferenceSite, site["id"]),
            {
                "title": "Indicators test",
                "canonical_url": "https://example.org/reports/indicators",
                "content_type": "text/markdown",
                "content_text": DOC_TEXT,
                "status": "ingested",
            },
            actor="test",
        )
        doc_id = doc.id
    yield instance, doc_id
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


def test_parameter_specs_expose_defaults(env, client):
    http, headers = client
    response = http.get("/api/v1/kb/extraction/params", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    specs = {item["key"]: item for item in body["params"]}
    assert "llm_max_chunks" in specs
    assert specs["llm_max_chunks"]["type"] == "int"
    assert specs["mode"]["choices"] == ["auto", "rules", "llm"]
    assert body["defaults"]["llm_max_chunks"] == specs["llm_max_chunks"]["default"]


def test_save_overrides_extract_and_read_detailed_record(env, client):
    instance, doc_id = env
    http, headers = client
    base = f"/api/v1/kb/instances/{instance.id}/documents/{doc_id}"

    # Save per-document overrides.
    saved = http.put(
        f"{base}/extraction-params",
        headers=headers,
        json={"params": {"llm_max_chunks": 5, "gazetteer": False, "mode": "rules"}},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["extraction_params"] == {
        "llm_max_chunks": 5,
        "gazetteer": False,
        "mode": "rules",
    }

    # Invalid parameter values are refused with a readable reason.
    bad = http.put(
        f"{base}/extraction-params",
        headers=headers,
        json={"params": {"llm_max_chunks": 0}},
    )
    assert bad.status_code == 400
    assert "llm_max_chunks" in bad.text

    # Re-extract with a different override for this run, persisted and re-indexed.
    run = http.post(
        f"{base}/extract?force=true",
        headers=headers,
        json={"params": {"llm_max_chunks": 3, "max_chars": 5000, "gazetteer": False}, "reindex": True},
    )
    assert run.status_code == 200, run.text
    run_body = run.json()
    assert run_body["extraction"]["stats"]["properties"] >= 1
    assert run_body["indexing"] is not None
    assert run_body["extraction_params"]["llm_max_chunks"] == 3

    detail = http.get(base, headers=headers)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["document"]["extraction_params"]["llm_max_chunks"] == 3
    assert body["extraction_param_specs"], "the modal receives the tunable parameter specs"
    extraction = body["extraction"]
    assert extraction["overrides"]["llm_max_chunks"] == 3
    assert extraction["effective_params"]["llm_max_chunks"] == 3
    assert extraction["effective_params"]["gazetteer"] is False
    assert extraction["method"] == "rules"
    assert extraction["state"] == "extracted"
    assert extraction["stats"]["properties"] == len(extraction["properties"])
    assert extraction["stats"]["triples"] == len(extraction["triples"])
    assert isinstance(extraction["triples"], list)
    assert extraction["properties"], "the rules table pass must produce property facts"
    assert extraction["rejected"] is not None
    assert extraction["unmapped"] is not None
    assert extraction["history"], "each run is recorded in the history"
    assert extraction["history"][-1]["overrides"]["max_chars"] == 5000
    assert extraction["graph_registration"] is not None
    assert extraction["graph_registration"]["extraction_version"] == extraction["version"]

    # The dedicated extraction endpoint returns the same detailed record.
    extraction_response = http.get(f"{base}/extraction", headers=headers)
    assert extraction_response.status_code == 200, extraction_response.text
    payload = extraction_response.json()
    assert payload["triples"] == extraction["triples"]
    assert payload["coverage"] == extraction["coverage"]
    assert payload["history"] == extraction["history"]

    # A second run appends to the history rather than replacing it.
    second = http.post(f"{base}/extract?force=true", headers=headers, json={"reindex": True})
    assert second.status_code == 200, second.text
    after = http.get(base, headers=headers).json()["extraction"]
    assert len(after["history"]) == len(extraction["history"]) + 1


def test_a_rejected_candidate_can_be_restored_and_stays_accepted(env, client):
    """Rejections are reversible; the override survives a later extraction."""
    instance, _existing_doc_id = env
    from app.models.sql.kb import KBEntity
    from app.services.kb import service
    from app.services.kb.session import instance_session

    text = (
        "## Person: the deal\n\n"
        "## Sector: Protection\n\n"
        "## Organisation: UNHCR\n"
    )
    with instance_session(instance.id) as (local, db):
        doc = service.upsert_candidate(
            db,
            local,
            None,
            {
                "title": "Rejected candidates test",
                "canonical_url": "https://example.org/reports/rejected",
                "content_type": "text/markdown",
                "content_text": text,
                "status": "ingested",
            },
            actor="test",
        )
        doc_id = doc.id

    http, headers = client
    base = f"/api/v1/kb/instances/{instance.id}/documents/{doc_id}"
    extracted = http.post(
        f"{base}/extract?force=true",
        headers=headers,
        json={"params": {"mode": "rules", "gazetteer": False}, "reindex": True},
    )
    assert extracted.status_code == 200, extracted.text
    detail = http.get(base, headers=headers).json()
    rejected = detail["extraction"]["rejected"]
    assert rejected, "the fixture must produce at least one rejection"
    first = rejected[0]
    assert first["kind"] == "entity"
    assert first.get("candidate"), "rejected candidates carry their payload"
    assert first.get("restorable") is True
    before_entities = detail["extraction"]["stats"]["entities"]

    restored = http.post(
        f"{base}/rejected/restore",
        headers=headers,
        json={"index": 0},
    )
    assert restored.status_code == 200, restored.text
    body = restored.json()
    assert body["kind"] == "entity"
    assert body["name"] == first["name"]

    after = http.get(base, headers=headers).json()
    assert len(after["extraction"]["rejected"]) == len(rejected) - 1
    assert after["extraction"]["stats"]["entities"] == before_entities + 1
    assert any(
        entry.get("name") == first["name"] for entry in after["extraction"]["entities"]
    )
    with instance_session(instance.id) as (local, db):
        entity = (
            db.query(KBEntity)
            .filter(
                KBEntity.instance_id == instance.id,
                KBEntity.name == first["name"],
                KBEntity.entity_type == first["entity_type"],
            )
            .one_or_none()
        )
        assert entity is not None
        assert entity.status in {"proposed", "mentioned", "confirmed"}

    # A later extraction must not reject the restored candidate again.
    again = http.post(
        f"{base}/extract?force=true",
        headers=headers,
        json={"reindex": True},
    )
    assert again.status_code == 200, again.text
    detail_again = http.get(base, headers=headers).json()
    names = [item.get("name") for item in detail_again["extraction"]["rejected"]]
    assert first["name"] not in names
    assert any(
        entry.get("name") == first["name"] for entry in detail_again["extraction"]["entities"]
    )
