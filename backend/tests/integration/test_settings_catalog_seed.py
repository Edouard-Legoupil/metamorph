"""The settings catalogue is present in the control database and queryable.

The control database's ``app_settings`` table is seeded by migration
``0025_settings_catalog``. The endpoint reads the table (falling back to the
in-code catalogue only when the table is empty), so a documented setting is
inspectable both with SQL and over HTTP.
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")


@pytest.fixture()
def engine():
    if not BASE_URL:
        pytest.skip("KB_TEST_DATABASE_URL not set")
    os.environ["DATABASE_URL"] = BASE_URL
    from sqlalchemy import create_engine

    from app.database import init_db

    init_db()
    eng = create_engine(BASE_URL)
    yield eng
    eng.dispose()


def test_migration_seeds_every_catalogue_entry(engine):
    from sqlalchemy import text

    from app.core.settings_catalog import CATALOG

    with engine.connect() as conn:
        applied = conn.execute(
            text(
                "SELECT 1 FROM schema_migrations "
                "WHERE version = '0025' AND scope = 'control'"
            )
        ).scalar()
        assert applied == 1, "control migration 0025_settings_catalog must run"
        count = conn.execute(text("SELECT count(*) FROM app_settings")).scalar()
        assert count >= len(CATALOG)
        row = conn.execute(
            text(
                "SELECT value, description, category, json_value "
                "FROM app_settings WHERE key = 'KB_EXTRACTION_LLM_MAX_CHUNKS'"
            )
        ).fetchone()
    assert row is not None, "the raised max-chunks setting must be documented"
    assert row[0] == "0"
    assert "auto" in row[1].lower()
    assert row[2] == "extraction"
    meta = row[3] if isinstance(row[3], dict) else {}
    assert meta.get("type") == "int"
    assert meta.get("scope") == "deployment"

    with engine.connect() as conn:
        secret = conn.execute(
            text("SELECT value, json_value FROM app_settings WHERE key = 'SECRET_KEY'")
        ).fetchone()
    assert secret is not None
    assert secret[0] is None, "secrets must not be stored in app_settings.value"
    secret_meta = secret[1] if isinstance(secret[1], dict) else {}
    assert secret_meta.get("secret") is True


def test_seeding_is_idempotent(engine):
    from sqlalchemy import text

    from app.core.settings_catalog import CATALOG, seed_app_settings

    with engine.connect() as conn:
        before = conn.execute(text("SELECT count(*) FROM app_settings")).scalar()
    assert seed_app_settings(engine) == len(CATALOG)
    assert seed_app_settings(engine) == len(CATALOG)
    with engine.connect() as conn:
        after = conn.execute(text("SELECT count(*) FROM app_settings")).scalar()
    assert after == before


def test_seeding_removes_rows_for_retired_settings(engine):
    from sqlalchemy import text

    from app.core.settings_catalog import CATALOG, seed_app_settings

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO app_settings (key, description, category) "
                "VALUES ('WIKIJS_API_KEY', 'retired', 'legacy') "
                "ON CONFLICT (key) DO NOTHING"
            )
        )
    seed_app_settings(engine)
    with engine.connect() as conn:
        gone = conn.execute(
            text("SELECT count(*) FROM app_settings WHERE key = 'WIKIJS_API_KEY'")
        ).scalar()
        total = conn.execute(text("SELECT count(*) FROM app_settings")).scalar()
    assert gone == 0
    assert total == len(CATALOG)


def test_system_settings_endpoint_returns_the_documented_catalogue(engine):
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.core.settings_catalog import CATALOG
    from app.main import app

    key = (settings.mcp_api_keys or ["changeme"])[0]
    client = TestClient(app)
    response = client.get("/api/v1/system/settings", headers={"X-API-Key": key})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "database"
    assert body["count"] >= len(CATALOG)
    by_key = {item["key"]: item for item in body["settings"]}
    max_chunks = by_key["KB_EXTRACTION_LLM_MAX_CHUNKS"]
    assert max_chunks["default"] == "0"
    assert max_chunks["category"] == "extraction"
    assert max_chunks["description"]
    # Secrets report configuration state, never a value.
    secret = by_key["SECRET_KEY"]
    assert secret["secret"] is True
    assert secret["current"] is None
    assert secret["value"] is None
