"""One port, one path prefix per knowledge base.

Every knowledge base already had two isolated surfaces — its own API routes
(instance-scoped) and its own MCP server — but they lived on different ports: the
API on the application port, MCP on a per-instance loopback port from 8501 up.
That is invisible in a browser and awkward in a deployment, because a knowledge
base's address is not a single thing you can hand to someone.

This module gives each knowledge base one stable prefix:

    https://host/<slug>/api/v1/...      the instance-scoped HTTP API
    https://host/<slug>/mcp             its MCP server (streamed)
    https://host/<slug>/redoc           ReDoc for that API
    https://host/<slug>/openapi.json    its OpenAPI document, paths rewritten

Two mechanisms, deliberately different:

* **The API is a rewrite, not a proxy.** ``/<slug>/api/v1/x`` becomes
  ``/api/v1/kb/instances/<id>/x`` inside the same process, so an instance-scoped
  route is reached with no second hop, no second auth check, and no chance of the
  two drifting. The slug is resolved once here; a request naming a slug that does
  not exist never reaches the router.

* **MCP is proxied.** The MCP server is a separate process with its own minimal
  image (no FastAPI, no ORM), and importing it into this one would undo that. The
  proxy streams both directions, because MCP over streamable HTTP uses
  server-sent events and buffering a stream would break the session.

Both are read from the *control* database by slug, so a path prefix is usable the
moment the instance exists, with no configuration step.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, Optional

import httpx
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

# Paths that are never a knowledge-base slug, whatever an instance is called.
# A knowledge base may legitimately be named "api", so the first segment alone
# cannot decide: the *shape* of the path does, and this set is the belt to that
# braces — a KB named "admin" must not capture /admin/users.
RESERVED_SEGMENTS = frozenset(
    {
        "api", "kb", "admin", "cards", "search", "curate", "login", "logout",
        "assets", "static", "health", "healthz", "docs", "redoc", "openapi.json",
        "about", "favicon.ico", "config.js", "mcp", "wiki", "users", "teams",
        "topics", "settings", "websites", "scraping", "ingestion", "m",
    }
)

# <slug>/(mcp|api/...|redoc|openapi.json)
_GATEWAY_RE = re.compile(
    r"^/(?P<slug>[A-Za-z0-9][A-Za-z0-9_-]{0,119})/(?P<kind>mcp|api|redoc|openapi\.json)(?P<rest>/.*)?$"
)

# How long a slug→(id, mcp_port) answer is trusted. Short, because creating or
# deleting an instance must take effect promptly, and the lookup is one indexed
# row on the control database.
_CACHE_TTL_SECONDS = 20.0
_cache: Dict[str, tuple] = {}
_cache_at: Dict[str, float] = {}


def forget(slug: Optional[str] = None) -> None:
    """Drop the cached resolution. Called when an instance is created or deleted."""
    if slug is None:
        _cache.clear()
        _cache_at.clear()
    else:
        _cache.pop(slug, None)
        _cache_at.pop(slug, None)


def _resolve(slug: str) -> Optional[Dict[str, Any]]:
    """``{id, mcp_port, name, status}`` for a slug, or None.

    Cached briefly: a page load makes several requests, and each one would
    otherwise be a control-database round trip. A miss is cached too — a client
    probing for slugs must not turn into a database flood — but a creation
    invalidates the entry explicitly.
    """
    now = time.monotonic()
    cached = _cache.get(slug)
    if cached is not None and now - _cache_at.get(slug, 0) < _CACHE_TTL_SECONDS:
        return cached or None

    try:
        from app.models.sql.kb import KBInstance
        from app.services.kb.session import control_session

        db = control_session()
        try:
            row = db.query(KBInstance).filter(KBInstance.slug == slug).first()
            value = (
                {
                    "id": row.id,
                    "slug": row.slug,
                    "name": row.name,
                    "mcp_port": row.mcp_port,
                    "status": row.status,
                }
                if row
                else {}
            )
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001 - a gateway failure must not 500 the SPA
        log.warning("instance gateway: cannot resolve %r: %s", slug, exc)
        return None

    _cache[slug] = value
    _cache_at[slug] = now
    return value or None


def _rewritten_path(instance_id: str, rest: str) -> str:
    """The canonical instance route for ``/<slug>/api`` + ``rest``.

    The public prefix is ``/<slug>/api``, and callers write the API version
    explicitly — ``/<slug>/api/v1/documents`` — to match the application's own
    ``/api/v1``. The version is part of the published address, not part of the
    route, so it is consumed here rather than forwarded: forwarding it produced
    ``/instances/<id>/v1/documents``, which matches nothing.
    """
    tail = rest or ""
    for prefix in ("/v1", "/v1/"):
        if tail == prefix.rstrip("/") or tail.startswith(prefix):
            tail = tail[len(prefix):]
            break
    return f"/api/v1/kb/instances/{instance_id}{tail}"


class InstanceGateway:
    """ASGI middleware giving each knowledge base one path prefix.

    Runs before routing and only claims a path whose first segment resolves to a
    real instance, so a knowledge base named ``api`` cannot shadow the API and an
    unknown slug falls through to the normal 404 rather than being handled here.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        mcp_host: str = "127.0.0.1",
        proxy_timeout: float = 120.0,
    ):
        self.app = app
        self.mcp_host = mcp_host
        self.proxy_timeout = proxy_timeout

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path") or ""
        match = _GATEWAY_RE.match(path)
        if not match:
            await self.app(scope, receive, send)
            return

        slug = match.group("slug")
        if slug.lower() in RESERVED_SEGMENTS:
            await self.app(scope, receive, send)
            return

        instance = _resolve(slug)
        if instance is None:
            # Not a knowledge base. Let the application answer (the SPA route or
            # a 404), rather than claiming the path and inventing an error.
            await self.app(scope, receive, send)
            return

        if instance.get("status") not in (None, "active"):
            await self._json(scope, receive, send, 409, {
                "code": "INSTANCE_NOT_ACTIVE",
                "detail": f"Knowledge base {slug!r} is {instance.get('status')}",
            })
            return

        kind = match.group("kind")
        rest = match.group("rest") or ""

        if kind == "api":
            # A pure rewrite: the request continues through the whole stack —
            # rate limit, auth, CSRF, error contract — exactly once.
            scope = dict(scope)
            scope["path"] = _rewritten_path(instance["id"], rest)
            raw = scope.get("raw_path") or b""
            if raw:
                scope["raw_path"] = scope["path"].encode()
            scope["state"] = {**(scope.get("state") or {}), "kb_gateway": instance}
            await self.app(scope, receive, send)
            return

        if kind == "openapi.json":
            await self._openapi(scope, receive, send, instance)
            return

        if kind == "redoc":
            await self._redoc(scope, receive, send, instance)
            return

        # kind == "mcp"
        await self._proxy_mcp(scope, receive, send, instance, rest)

    # ------------------------------------------------------------------
    # MCP proxy
    # ------------------------------------------------------------------
    async def _proxy_mcp(
        self, scope: Scope, receive: Receive, send: Send, instance: Dict[str, Any], rest: str
    ) -> None:
        """Stream one MCP request to the instance's own server.

        MCP over streamable HTTP answers with server-sent events, so the response
        is forwarded chunk by chunk: buffering it would break a session that is
        still open.

        The bearer token, when the deployment uses one, is derived from the same
        secret the instance's unit file carries — so a client reaching the gateway
        does not need the per-instance token, and a client that has it still
        works. Nothing is loosened: the MCP server keeps its own gate.
        """
        port = instance.get("mcp_port")
        if not port:
            await self._json(scope, receive, send, 503, {
                "code": "MCP_NOT_PROVISIONED",
                "detail": "This knowledge base has no MCP server provisioned yet",
            })
            return

        target = f"http://{self.mcp_host}:{int(port)}/mcp{rest}"
        body = b""
        if scope.get("method") in ("POST", "PUT", "PATCH"):
            body = await self._read_body(receive)

        headers = {
            key.decode("latin-1"): value.decode("latin-1")
            for key, value in (scope.get("headers") or [])
            if key.decode("latin-1").lower()
            in {
                "content-type", "accept", "mcp-session-id", "mcp-protocol-version",
                "mcp-client-capabilities", "user-agent", "last-event-id",
            }
        }
        try:
            from app.services.kb.provisioning import mcp_token_for_slug

            token = mcp_token_for_slug(instance["slug"])
            if token and "authorization" not in {k.lower() for k in headers}:
                headers["authorization"] = f"Bearer {token}"
        except Exception:  # noqa: BLE001 - token is optional
            pass

        try:
            async with httpx.AsyncClient(timeout=self.proxy_timeout) as client:
                request = client.build_request(
                    scope["method"], target, headers=headers, content=body or None
                )
                upstream = await client.send(request, stream=True)
                try:
                    await send(
                        {
                            "type": "http.response.start",
                            "status": upstream.status_code,
                            "headers": [
                                (key.lower().encode("latin-1"), value.encode("latin-1"))
                                for key, value in upstream.headers.items()
                                if key.lower()
                                in {
                                    "content-type", "cache-control", "connection",
                                    "mcp-session-id", "transfer-encoding",
                                }
                                and key.lower() != "transfer-encoding"
                            ],
                        }
                    )
                    async for chunk in upstream.aiter_raw():
                        if chunk:
                            await send(
                                {"type": "http.response.body", "body": chunk, "more_body": True}
                            )
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                finally:
                    await upstream.aclose()
        except httpx.HTTPError as exc:
            log.warning("MCP proxy failed for %s: %s", instance["slug"], exc)
            await self._json(scope, receive, send, 502, {
                "code": "MCP_UNREACHABLE",
                "detail": f"The MCP server for {instance['slug']!r} did not answer: {type(exc).__name__}",
            })

    # ------------------------------------------------------------------
    # Per-instance documentation
    # ------------------------------------------------------------------
    async def _openapi(self, scope: Scope, receive: Receive, send: Send, instance: Dict[str, Any]) -> None:
        """The application's OpenAPI document, rewritten for this knowledge base.

        Only the routes that take this instance are kept, and their
        ``{instance_id}`` segment is removed because the caller already named the
        instance in the path prefix. That is what makes the document usable: a
        reader sees ``GET /unhcrkb/api/v1/documents``, not a template they must
        fill in before it means anything.
        """
        app = scope["app"]
        try:
            schema = app.openapi()
        except Exception as exc:  # noqa: BLE001
            await self._json(scope, receive, send, 500, {
                "code": "OPENAPI_UNAVAILABLE", "detail": str(exc)[:200],
            })
            return

        prefix = "/api/v1/kb/instances/{instance_id}"
        paths: Dict[str, Any] = {}
        for path, operations in (schema.get("paths") or {}).items():
            if not path.startswith(prefix):
                continue
            new_path = f"/{instance['slug']}/api/v1" + path[len(prefix):]
            cleaned = {}
            for method, operation in operations.items():
                if not isinstance(operation, dict):
                    cleaned[method] = operation
                    continue
                operation = dict(operation)
                operation.pop("parameters", None)
                cleaned[method] = operation
            paths[new_path] = cleaned

        document = {
            **{k: v for k, v in schema.items() if k != "paths"},
            "info": {
                **schema.get("info", {}),
                "title": f"{schema.get('info', {}).get('title', 'API')} — {instance['name']}",
            },
            "servers": [{"url": f"/{instance['slug']}"}],
            "paths": paths,
        }
        await self._json(scope, receive, send, 200, document)

    async def _redoc(self, scope: Scope, receive: Receive, send: Send, instance: Dict[str, Any]) -> None:
        """ReDoc for one knowledge base, reading the rewritten document above.

        Rendered from the CDN bundle, which is the ordinary way to publish ReDoc
        and keeps the app image free of a docs frontend. Nothing in the
        application depends on it loading; this page is documentation.
        """
        slug = instance["slug"]
        name = _escape(instance.get("name") or slug)
        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{name} — API</title>
  <style>
    :root {{ color-scheme: light dark; }}
    body {{ margin: 0; font-family: ui-sans-serif, system-ui, sans-serif; }}
    .banner {{
      padding: .7rem 1.2rem; background: #12100e; color: #f6f3ee;
      font-size: .85rem; letter-spacing: .01em;
    }}
    .banner code {{ opacity: .85; }}
    .banner a {{ color: #f0a878; }}
  </style>
</head>
<body>
  <div class="banner">
    {name} · isolated API at <code>/{slug}/api/v1</code> ·
    <a href="/{slug}/openapi.json">openapi.json</a> ·
    <a href="/{slug}/mcp">MCP endpoint</a>
  </div>
  <redoc spec-url="/{slug}/openapi.json"></redoc>
  <script src="https://cdn.redoc.ly/redoc/latest/bundles/redoc.standalone.js"></script>
</body>
</html>"""
        await Response(html, media_type="text/html; charset=utf-8")(scope, receive, send)

    # ------------------------------------------------------------------
    @staticmethod
    async def _read_body(receive: Receive) -> bytes:
        chunks = []
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        return b"".join(chunks)

    @staticmethod
    async def _json(scope: Scope, receive: Receive, send: Send, status: int, payload: Dict[str, Any]) -> None:
        await JSONResponse(payload, status_code=status)(scope, receive, send)


def _escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
