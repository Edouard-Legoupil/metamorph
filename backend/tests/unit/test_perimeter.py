"""Tests for the problem-details error contract, rate limiter and outbound guard.

These are the perimeter behaviours: a client must be able to branch on a stable
``code``, a burst must be refused with ``Retry-After``, and a URL pointing at a
private address must never be fetched.
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.core import errors
from app.core.rate_limit import RateLimitMiddleware, SlidingWindowLimiter
from app.services import net_guard


# ----------------------------------------------------------------------
# Problem details
# ----------------------------------------------------------------------
class _Body(BaseModel):
    name: str


@pytest.fixture()
def client():
    from app.core.observability import RequestContextMiddleware

    app = FastAPI()
    errors.install(app)
    app.add_middleware(RequestContextMiddleware)

    @app.get("/boom")
    def boom():
        raise errors.ProblemError(503, "vector store is down", code=errors.CODES["unavailable"])

    @app.get("/missing")
    def missing():
        from fastapi import HTTPException

        raise HTTPException(404, "no such thing")

    @app.post("/validate")
    def validate(body: _Body):
        return body

    @app.get("/crash")
    def crash():
        raise RuntimeError("connection string leaked here")

    return TestClient(app, raise_server_exceptions=False)


def test_problem_media_type_and_members(client):
    response = client.get("/boom")
    assert response.status_code == 503
    assert response.headers["content-type"].startswith(errors.PROBLEM_MEDIA_TYPE)
    body = response.json()
    assert body["code"] == errors.CODES["unavailable"]
    assert body["title"] == "Service Unavailable"
    assert body["detail"] == "vector store is down"
    assert body["instance"] == "/boom"
    assert body["request_id"]


def test_http_exception_is_rendered_as_a_problem(client):
    body = client.get("/missing").json()
    assert body["status"] == 404
    assert body["code"] == errors.CODES["not_found"]


def test_validation_error_lists_field_paths(client):
    response = client.post("/validate", json={})
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == errors.CODES["validation_error"]
    assert any(item["field"] == "name" for item in body["errors"])


def test_unhandled_exception_does_not_leak_its_message(client):
    response = client.get("/crash")
    assert response.status_code == 500
    body = response.json()
    assert "connection string" not in json.dumps(body)
    assert body["code"] == errors.CODES["internal_error"]


def test_request_id_round_trips(client):
    response = client.get("/boom", headers={"X-Request-ID": "abc12345def"})
    assert response.headers["X-Request-ID"] == "abc12345def"
    assert response.json()["request_id"] == "abc12345def"


def test_a_hostile_request_id_is_replaced(client):
    hostile = "abc\r\nX-Injected: yes"
    response = client.get("/boom", headers={"X-Request-ID": hostile})
    assert "\n" not in response.headers["X-Request-ID"]
    assert response.headers["X-Request-ID"] != hostile


# ----------------------------------------------------------------------
# Rate limiting
# ----------------------------------------------------------------------
def test_limiter_allows_then_refuses_within_a_window():
    limiter = SlidingWindowLimiter(limit=2, window_seconds=60)
    assert limiter.hit("1.2.3.4", now=0)[0] is True
    assert limiter.hit("1.2.3.4", now=1)[0] is True
    allowed, remaining, retry_after = limiter.hit("1.2.3.4", now=2)
    assert allowed is False
    assert remaining == 0
    assert 0 < retry_after <= 60


def test_limiter_refills_after_the_window():
    limiter = SlidingWindowLimiter(limit=1, window_seconds=10)
    assert limiter.hit("k", now=0)[0] is True
    assert limiter.hit("k", now=1)[0] is False
    assert limiter.hit("k", now=11)[0] is True


def test_limiter_isolates_keys():
    limiter = SlidingWindowLimiter(limit=1, window_seconds=60)
    assert limiter.hit("a", now=0)[0] is True
    assert limiter.hit("b", now=0)[0] is True


def test_rate_limit_middleware_returns_429_with_retry_after():

    app = FastAPI()

    @app.get("/api/v1/thing")
    def thing():
        return {"ok": True}

    app.add_middleware(RateLimitMiddleware, limit=1, auth_limit=1, enabled=True)
    client = TestClient(app)
    assert client.get("/api/v1/thing").status_code == 200
    response = client.get("/api/v1/thing")
    assert response.status_code == 429
    assert response.headers["Retry-After"]
    assert response.json()["code"] == errors.CODES["rate_limited"]


def test_health_is_exempt_from_rate_limiting():
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"status": "ok"}

    app.add_middleware(RateLimitMiddleware, limit=1, auth_limit=1, enabled=True)
    client = TestClient(app)
    for _ in range(5):
        assert client.get("/health").status_code == 200


# ----------------------------------------------------------------------
# Outbound network guard
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/admin",
        "http://localhost:5432/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://192.168.1.1/",
        "file:///etc/passwd",
        "http://metadata.google.internal/",
    ],
)
def test_private_and_metadata_destinations_are_blocked(url):
    with pytest.raises(net_guard.BlockedDestination):
        net_guard.check_url(url, allowed_cidrs=[])


def test_allowlist_permits_an_operators_own_network():
    # 10.0.0.0/8 is refused by default; allowlisted it resolves to an address
    # literal here only if that literal is in the allowlist.
    net_guard.check_url("http://10.1.2.3/", allowed_cidrs=["10.0.0.0/8"])


def test_link_local_can_never_be_allowlisted():
    with pytest.raises(net_guard.BlockedDestination):
        net_guard.check_url("http://169.254.169.254/", allowed_cidrs=["169.254.0.0/16"])


def test_non_http_schemes_are_refused():
    with pytest.raises(net_guard.BlockedDestination):
        net_guard.check_url("ftp://example.org/file")


def test_invalid_allowlist_entry_cannot_be_honoured(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "outbound_allowed_cidrs", ["169.254.0.0/16"])
    with pytest.raises(ValueError):
        net_guard.validate_configuration()


# ----------------------------------------------------------------------
# Instance-session errors reach the client as clear statuses
# ----------------------------------------------------------------------
def test_missing_instance_is_a_404_not_a_500():
    from app.services.kb.session import InstanceNotFound

    app = FastAPI()
    errors.install(app)

    @app.get("/instances/{instance_id}")
    def get_instance(instance_id: str):
        raise InstanceNotFound(f"Knowledge base instance {instance_id} not found")

    response = TestClient(app, raise_server_exceptions=False).get("/instances/nope")
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == errors.CODES["not_found"]
    assert "nope" in body["detail"]


def test_unavailable_instance_is_a_503():
    from app.services.kb.session import InstanceUnavailable

    app = FastAPI()
    errors.install(app)

    @app.get("/instances/{instance_id}/documents")
    def documents(instance_id: str):
        raise InstanceUnavailable("database was dropped")

    response = TestClient(app, raise_server_exceptions=False).get("/instances/x/documents")
    assert response.status_code == 503
    assert response.json()["code"] == errors.CODES["unavailable"]


# ----------------------------------------------------------------------
# /config.js publishes an origin, not a path prefix
# ----------------------------------------------------------------------
def test_public_config_reports_an_origin_not_a_version_prefix():
    """Regression: `/config.js` published `apiBaseUrl: "/api/v1"` while every
    caller already built `/api/v1/...`, so the SPA requested
    `/api/v1/api/v1/kb/instances` — 404 for GET, 405 for POST from the static
    mount, and the instances page silently failed to load.
    """
    from app.core.config import settings

    config = settings.public_config()
    assert config["apiBaseUrl"] == "", "same origin must be expressed as empty"
    assert not config["apiBaseUrl"].endswith("/api/v1")


def test_a_configured_origin_is_reported_without_a_trailing_slash(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "api_public_base_url", "https://api.example.org/")
    assert settings.public_config()["apiBaseUrl"] == "https://api.example.org"
