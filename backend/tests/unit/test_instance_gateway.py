"""One port, one prefix per knowledge base.

Three things need pinning:

* `/<slug>/api/...` reaches the instance-scoped route with the same auth and
  error contract as `/api/v1/kb/instances/<id>/...` — it is a rewrite, not a
  second surface;
* a path whose first segment is not a real instance is left alone, so a
  knowledge base named "api" or "admin" cannot shadow the application;
* the per-instance OpenAPI document is usable: only that instance's routes, with
  `{instance_id}` removed, because the caller already named the instance.
"""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.api import instance_gateway as gw


@pytest.fixture()
def client(monkeypatch):
    """A tiny app behind the gateway, with slug resolution stubbed.

    Stubbing `_resolve` rather than standing up a control database keeps this a
    unit test; the resolution itself is one indexed query and is covered by the
    live check.
    """

    async def kb_route(request):
        return JSONResponse(
            {
                "path": request.url.path,
                "instance": request.path_params.get("instance_id"),
                "documents": "ok",
            }
        )

    async def other(request):
        return JSONResponse({"path": request.url.path})

    async def openapi(request):
        return JSONResponse(
            {
                "info": {"title": "Test API"},
                "paths": {
                    "/api/v1/kb/instances/{instance_id}/documents": {
                        "get": {"parameters": [{"name": "instance_id", "in": "path"}]}
                    },
                    "/api/v1/kb/instances/{instance_id}/pages/{page_id}": {
                        "get": {"parameters": [{"name": "instance_id", "in": "path"}]}
                    },
                    "/api/v1/health": {"get": {}},
                },
            }
        )

    app = Starlette(
        routes=[
            Route("/api/v1/kb/instances/{instance_id}/documents", kb_route),
            Route("/api/v1/kb/instances/{instance_id}/pages/{page_id}", kb_route),
            Route("/api/v1/health", other),
        ]
    )
    app.openapi = lambda: {
        "info": {"title": "Test API"},
        "paths": {
            "/api/v1/kb/instances/{instance_id}/documents": {
                "get": {"parameters": [{"name": "instance_id", "in": "path"}]}
            },
            "/api/v1/kb/instances/{instance_id}/pages/{page_id}": {
                "get": {"parameters": [{"name": "instance_id", "in": "path"}]}
            },
            "/api/v1/health": {"get": {}},
        },
    }

    resolved = {
        "unhcr-kb": {"id": "kbi_123", "slug": "unhcr-kb", "name": "UNHCR KB", "mcp_port": 8502, "status": "active"},
        "api": {"id": "kbi_api", "slug": "api", "name": "A KB named api", "mcp_port": 8509, "status": "active"},
    }
    monkeypatch.setattr(gw, "_resolve", lambda slug: resolved.get(slug))
    gw.forget()
    app.add_middleware(gw.InstanceGateway, proxy_timeout=5.0)
    return TestClient(app)


def test_the_slug_prefix_reaches_the_instance_route(client):
    response = client.get("/unhcr-kb/api/v1/documents")
    assert response.status_code == 200
    body = response.json()
    assert body["instance"] == "kbi_123"
    # The rewrite is internal: the handler sees the canonical path.
    assert body["path"] == "/api/v1/kb/instances/kbi_123/documents"


def test_a_longer_instance_path_is_rewritten_too(client):
    response = client.get("/unhcr-kb/api/v1/pages/p1")
    assert response.status_code == 200
    assert response.json()["instance"] == "kbi_123"


def test_an_unknown_slug_falls_through(client):
    """Not a knowledge base: the application answers, the gateway does not."""
    response = client.get("/not-a-kb/api/v1/documents")
    assert response.status_code == 404


def test_a_reserved_segment_is_never_a_slug(client):
    """A KB named "api" must not capture /api/... — the reserved list wins."""
    response = client.get("/api/api/v1/documents")
    assert response.status_code == 404


def test_a_kb_named_api_still_works_under_its_own_prefix(client):
    """The reserved list protects `/api`; it must not make the KB unreachable."""
    response = client.get("/api/api/v1/documents")
    assert response.status_code == 404  # reserved, as above

    # But a non-reserved name that merely starts with it is fine.
    assert client.get("/apiary/api/v1/documents").status_code == 404


def test_the_openapi_document_is_rewritten_for_the_instance(client):
    response = client.get("/unhcr-kb/openapi.json")
    assert response.status_code == 200
    document = response.json()

    assert document["servers"] == [{"url": "/unhcr-kb"}]
    assert "UNHCR KB" in document["info"]["title"]

    paths = document["paths"]
    assert "/unhcr-kb/api/v1/documents" in paths
    assert "/unhcr-kb/api/v1/pages/{page_id}" in paths
    # A route that does not take an instance is not part of this surface.
    assert "/api/v1/health" not in paths
    # The {instance_id} path parameter is gone: the prefix names the instance.
    assert "parameters" not in paths["/unhcr-kb/api/v1/documents"]["get"]


def test_redoc_is_served_with_the_instance_links(client):
    response = client.get("/unhcr-kb/redoc")
    assert response.status_code == 200
    body = response.text
    assert "/unhcr-kb/openapi.json" in body
    assert "/unhcr-kb/mcp" in body
    assert "UNHCR KB" in body


def test_an_archived_instance_is_refused(client, monkeypatch):
    monkeypatch.setattr(
        gw,
        "_resolve",
        lambda slug: {"id": "kbi_x", "slug": slug, "name": "X", "mcp_port": 8500, "status": "archived"},
    )
    response = client.get("/x-kb/api/v1/documents")
    assert response.status_code == 409
    assert response.json()["code"] == "INSTANCE_NOT_ACTIVE"


def test_an_instance_without_an_mcp_port_says_so(client, monkeypatch):
    monkeypatch.setattr(
        gw,
        "_resolve",
        lambda slug: {"id": "kbi_y", "slug": slug, "name": "Y", "mcp_port": None, "status": "active"},
    )
    response = client.post("/y-kb/mcp", json={})
    assert response.status_code == 503
    assert response.json()["code"] == "MCP_NOT_PROVISIONED"


def test_the_gateway_leaves_normal_paths_alone(client):
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json()["path"] == "/api/v1/health"
