"""Unit tests for the application surface: health, auth and error contract."""
from fastapi.testclient import TestClient
from app.main import app


client = TestClient(app)


def test_health_check():
    """Liveness lives at /health.

    "/" serves the SPA bundle, and the StaticFiles mount at "/" shadows any route
    declared after it -- which is why the old @app.get("/") was unreachable.
    """
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["environment"]


def test_endpoint_error_handling():
    """Test API error handling."""
    response = client.get("/nonexistent-endpoint")
    assert response.status_code == 404

    response = client.post("/health")
    assert response.status_code == 405  # Method not allowed


def test_legacy_endpoints_are_gone():
    """The retired single-tenant API surface is not mounted any more."""
    for path in (
        "/api/v1/websites",
        "/api/v1/topics",
        "/api/v1/knowledge-cards",
        "/api/v1/knowledge-graph/entities",
        "/api/v1/vector/stats",
        "/api/v1/agentic/health",
        "/api/v1/analytics/overview",
        "/api/v1/sources/",
    ):
        assert client.get(path).status_code == 404, path
