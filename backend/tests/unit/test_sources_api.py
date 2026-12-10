"""
Unit tests for the source-registry API surface.

Uses FastAPI's TestClient with a mocked registry loader, so these run without a
database or a populated registry file. What they pin is the contract: a broken
registry must not look like an empty one, and the sync endpoint must refuse an
invalid registry rather than half-applying it.
"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.endpoints import sources as sources_endpoint
from app.core.security import get_api_key
from app.database import get_db
from app.services import source_registry


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(sources_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_api_key] = lambda: "test-key"
    app.dependency_overrides[get_db] = lambda: MagicMock()
    return TestClient(app)


VALID = {
    "version": "1.0.0",
    "owner": "team",
    "sources": [
        {"id": "site-one", "kind": "website", "enabled": True,
         "url": "https://one.test", "scrape_frequency": "weekly"},
        {"id": "docs-one", "kind": "document", "enabled": True, "locator": "originals"},
    ],
    "_path": "/tmp/sources.yaml",
}


class TestListSources:
    def test_returns_summary_and_entries(self, client):
        with patch.object(source_registry, "load", return_value=dict(VALID)):
            r = client.get("/api/v1/sources/")
        assert r.status_code == 200
        body = r.json()
        assert body["valid"] is True
        assert body["summary"]["total"] == 2
        assert len(body["sources"]) == 2

    def test_enabled_only_filter(self, client):
        data = dict(VALID)
        data["sources"] = list(VALID["sources"]) + [
            {"id": "off-one", "kind": "feed", "enabled": False, "locator": "x"}
        ]
        with patch.object(source_registry, "load", return_value=data):
            r = client.get("/api/v1/sources/?enabled_only=true")
        assert [s["id"] for s in r.json()["sources"]] == ["site-one", "docs-one"]

    def test_broken_registry_is_a_500_not_an_empty_list(self, client):
        """'no sources' and 'the file is broken' must never look the same."""
        with patch.object(
            source_registry,
            "load",
            side_effect=source_registry.RegistryError("boom"),
        ):
            r = client.get("/api/v1/sources/")
        assert r.status_code == 500
        assert "boom" in r.json()["detail"]

    def test_invalid_entries_are_reported_in_the_body(self, client):
        bad = {"sources": [{"id": "X", "kind": "website"}], "_path": "p"}
        with patch.object(source_registry, "load", return_value=bad):
            r = client.get("/api/v1/sources/")
        body = r.json()
        assert body["valid"] is False
        assert body["problems"]


class TestValidateEndpoint:
    def test_valid_registry(self, client):
        with patch.object(source_registry, "load", return_value=dict(VALID)):
            r = client.get("/api/v1/sources/validate")
        assert r.json() == {"valid": True, "problems": []}

    def test_unreadable_registry_reports_the_error(self, client):
        with patch.object(
            source_registry, "load", side_effect=source_registry.RegistryError("nope")
        ):
            r = client.get("/api/v1/sources/validate")
        body = r.json()
        assert body["valid"] is False
        assert "nope" in body["problems"][0]


class TestSyncEndpoint:
    def test_refuses_an_invalid_registry(self, client):
        bad = {"sources": [{"id": "X", "kind": "website"}], "_path": "p"}
        with patch.object(source_registry, "load", return_value=bad):
            r = client.post("/api/v1/sources/sync")
        assert r.status_code == 400

    def test_syncs_when_valid(self, client):
        with patch.object(source_registry, "load", return_value=dict(VALID)), patch.object(
            source_registry, "sync_websites", return_value={"created": 1, "updated": 0}
        ) as sync:
            r = client.post("/api/v1/sources/sync")
        assert r.status_code == 200
        assert r.json()["created"] == 1
        sync.assert_called_once()


class TestDiffEndpoint:
    def test_reports_both_directions(self, client):
        with patch.object(source_registry, "load", return_value=dict(VALID)), patch.object(
            source_registry,
            "diff_against_db",
            return_value={
                "registered_websites": ["https://one.test"],
                "in_database": ["https://one.test", "https://extra.test"],
                "in_db_not_registered": ["https://extra.test"],
                "registered_not_in_db": [],
            },
        ):
            r = client.get("/api/v1/sources/diff")
        body = r.json()
        assert body["in_db_not_registered"] == ["https://extra.test"]
