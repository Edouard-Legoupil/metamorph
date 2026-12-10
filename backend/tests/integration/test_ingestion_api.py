"""Integration tests for the ingestion API surface.

Replaces a file that asserted a route (``POST /api/v1/websites/{id}/ingestion``)
and an ``IngestionJob(website_id=...)`` constructor that no longer exist: the
job model keys on ``discovered_file_id``, and ingestion is now listed through
``/api/v1/ingestion/list``. The tests below exercise what the API actually
serves, including the authentication contract every route now shares.
"""

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app

client = TestClient(app)


@pytest.fixture(scope="module")
def auth_headers():
    return {"X-API-Key": settings.mcp_api_keys[0]}


def test_ingestion_list_requires_authentication():
    assert client.get("/api/v1/ingestion/list").status_code == 401


def test_ingestion_list_returns_an_array_with_a_valid_key(auth_headers):
    response = client.get("/api/v1/ingestion/list", headers=auth_headers)
    assert response.status_code == 200
    assert isinstance(response.json(), list)


def test_ingestion_list_honours_pagination_bounds(auth_headers):
    assert (
        client.get("/api/v1/ingestion/list?limit=0", headers=auth_headers).status_code
        == 422
    )
    assert (
        client.get("/api/v1/ingestion/list?limit=9999", headers=auth_headers).status_code
        == 422
    )


def test_unknown_ingestion_route_is_a_problem_details_404(auth_headers):
    response = client.get("/api/v1/ingestion/does-not-exist", headers=auth_headers)
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "NOT_FOUND"
    assert body["request_id"]


def test_unauthenticated_error_is_problem_details():
    response = client.get("/api/v1/ingestion/list")
    assert response.status_code == 401
    body = response.json()
    assert body["code"] == "AUTH_REQUIRED"
    assert response.headers["content-type"].startswith("application/problem+json")
