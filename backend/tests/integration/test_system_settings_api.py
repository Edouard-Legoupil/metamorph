"""The administration screen can set every deployment setting.

Exercises the real API against the control database: validation, persistence in
``app_settings.override_value``, hot application to module constants and the
process environment, write-only secrets, and restart-required semantics.
"""

from __future__ import annotations

import os

import pytest

from app.core.settings_catalog import CATALOG

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")


@pytest.fixture()
def env():
    if not BASE_URL:
        pytest.skip("KB_TEST_DATABASE_URL not set")
    os.environ["DATABASE_URL"] = BASE_URL
    os.environ.setdefault("KB_DISCOVERY_SCHEDULER", "off")
    os.environ.setdefault("KB_EXTRACTION_MODE", "rules")

    from app.database import engine, init_db
    from app.core import runtime_settings

    init_db()
    yield engine, runtime_settings
    # Never leave an override behind for another test or a later run.
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("UPDATE app_settings SET override_value = NULL"))
    runtime_settings.refresh(force=True)


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.main import app

    key = (settings.mcp_api_keys or ["changeme"])[0]
    return TestClient(app), {"X-API-Key": key}


def _by_key(payload):
    return {item["key"]: item for item in payload["settings"]}


def test_get_settings_lists_all_settings_as_editable(env, client):
    http, headers = client
    response = http.get("/api/v1/system/settings", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["count"] >= len(CATALOG)
    items = _by_key(body)
    deployment = [item for item in body["settings"] if item["scope"] == "deployment"]
    assert all(item["is_editable"] for item in deployment)
    assert all(item["is_editable"] for item in body["settings"] if item["scope"] == "instance")
    assert items["KB_EXTRACTION_LLM_MAX_CHUNKS"]["restart_required"] is False
    assert items["KB_EXTRACTION_MODE"]["choices"] == ["auto", "rules", "llm"]
    assert items["DATABASE_URL"]["restart_required"] is True
    assert items["SECRET_KEY"]["current"] is None
    assert items["SECRET_KEY"]["override_value"] is None


def test_patch_applies_hot_settings_and_persists_override(env, client):
    from sqlalchemy import text

    from app.services.kb import extraction

    engine, runtime_settings = env
    http, headers = client
    before = extraction.LLM_MAX_CHUNKS
    response = http.patch(
        "/api/v1/system/settings",
        headers=headers,
        json={"values": {
            "KB_EXTRACTION_LLM_MAX_CHUNKS": "12",
            "KB_GAZETTEER_DISCOVERY": False,
        }},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body["updated"]) == {"KB_EXTRACTION_LLM_MAX_CHUNKS", "KB_GAZETTEER_DISCOVERY"}
    items = _by_key(body)
    item = items["KB_EXTRACTION_LLM_MAX_CHUNKS"]
    assert item["override_value"] == "12"
    assert item["has_override"] is True
    assert item["source"] == "override"
    assert item["current"] == "12"
    assert items["KB_GAZETTEER_DISCOVERY"]["override_value"] == "false"

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT override_value, updated_by FROM app_settings WHERE key = :k"),
            {"k": "KB_EXTRACTION_LLM_MAX_CHUNKS"},
        ).fetchone()
    assert row[0] == "12"
    assert row[1]

    # Hot: the running process uses the new value immediately.
    assert runtime_settings.get_int("KB_EXTRACTION_LLM_MAX_CHUNKS") == 12
    assert extraction.LLM_MAX_CHUNKS == 12
    assert os.getenv("KB_GAZETTEER_DISCOVERY") == "false"
    assert extraction._gazetteer_enabled() is False

    # Re-seeding the catalogue documents must not erase the override.
    from app.core.settings_catalog import seed_app_settings

    seed_app_settings(engine)
    with engine.connect() as conn:
        still = conn.execute(
            text("SELECT override_value FROM app_settings WHERE key = :k"),
            {"k": "KB_EXTRACTION_LLM_MAX_CHUNKS"},
        ).scalar()
    assert still == "12"

    # Clearing restores environment/default and the module constant.
    cleared = http.patch(
        "/api/v1/system/settings",
        headers=headers,
        json={"values": {
            "KB_EXTRACTION_LLM_MAX_CHUNKS": None,
            "KB_GAZETTEER_DISCOVERY": None,
        }},
    )
    assert cleared.status_code == 200, cleared.text
    item = _by_key(cleared.json())["KB_EXTRACTION_LLM_MAX_CHUNKS"]
    assert item["has_override"] is False
    assert item["override_value"] is None
    assert extraction.LLM_MAX_CHUNKS == before
    assert os.getenv("KB_GAZETTEER_DISCOVERY") in (None, "on", "true")


def test_patch_validates_atomically_and_rejects_bad_values(env, client):
    from sqlalchemy import text

    engine, _ = env
    http, headers = client
    response = http.patch(
        "/api/v1/system/settings",
        headers=headers,
        json={"values": {
            "KB_EXTRACTION_LLM_MAX_CHUNKS": "11",
            "KB_EXTRACTION_MODE": "nonsense",
        }},
    )
    assert response.status_code == 422
    assert "KB_EXTRACTION_MODE" in response.text

    with engine.connect() as conn:
        override = conn.execute(
            text("SELECT override_value FROM app_settings WHERE key = :k"),
            {"k": "KB_EXTRACTION_LLM_MAX_CHUNKS"},
        ).scalar()
    assert override is None, "a rejected batch must not persist any part"

    assert http.patch(
        "/api/v1/system/settings", headers=headers,
        json={"values": {"KB_EXTRACTION_LLM_MAX_CHUNKS": "abc"}},
    ).status_code == 422
    assert http.patch(
        "/api/v1/system/settings", headers=headers,
        json={"values": {"NOT_A_REAL_KEY": "1"}},
    ).status_code == 404
    instance_response = http.patch(
        "/api/v1/system/settings", headers=headers,
        json={"values": {"instance.search.mode": "lexical"}},
    )
    assert instance_response.status_code == 400
    assert "instance" in instance_response.text.lower()


def test_secret_override_is_write_only_and_restart_setting_stays_pending(env, client):
    engine, _ = env
    http, headers = client
    response = http.put(
        "/api/v1/system/settings/LLM_API_KEY",
        headers=headers,
        json={"value": "test-write-only-secret"},
    )
    assert response.status_code == 200, response.text
    item = _by_key(response.json())["LLM_API_KEY"]
    assert item["secret"] is True
    assert item["has_override"] is True
    assert item["configured"] is True
    assert item["override_value"] is None
    assert item["current"] is None
    assert "test-write-only-secret" not in response.text
    assert os.getenv("LLM_API_KEY") == "test-write-only-secret"

    cleared = http.put(
        "/api/v1/system/settings/LLM_API_KEY",
        headers=headers,
        json={"value": None},
    )
    assert cleared.status_code == 200
    assert _by_key(cleared.json())["LLM_API_KEY"]["has_override"] is False

    # A restart-required setting is stored but not hot-applied.
    before_env = os.getenv("KB_JOB_WORKERS")
    pending = http.put(
        "/api/v1/system/settings/KB_JOB_WORKERS",
        headers=headers,
        json={"value": "3"},
    )
    assert pending.status_code == 200, pending.text
    item = _by_key(pending.json())["KB_JOB_WORKERS"]
    assert item["restart_required"] is True
    assert item["has_override"] is True
    assert item["override_value"] == "3"
    assert item["pending_restart"] is True
    assert os.getenv("KB_JOB_WORKERS") == before_env
    assert item["current"] == "2"

    cleared = http.patch(
        "/api/v1/system/settings", headers=headers,
        json={"values": {"KB_JOB_WORKERS": None}},
    )
    assert cleared.status_code == 200
    assert _by_key(cleared.json())["KB_JOB_WORKERS"]["has_override"] is False
