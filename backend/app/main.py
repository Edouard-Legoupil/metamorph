"""Application entry point: middleware, error handling, routers, SPA.

Order matters here and is deliberate:

1. **Trusted hosts** — refuse a request whose ``Host`` is not configured, before
   any work is done.
2. **Request context** — assign the request id and resolve the client IP, so
   every later layer (rate limit, auth, logging, errors) can use them.
3. **Rate limit** — cheap, and it must run before anything expensive.
4. **CORS** — configured from settings, never ``*`` with credentials.

Errors are rendered by one handler set (``app.core.errors``) as
``application/problem+json``. The SPA is mounted last, so it never shadows an
API route.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from starlette.responses import JSONResponse
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.core import errors
from app.core.config import settings
from app.core.observability import RequestContextMiddleware
from app.core.csrf import CSRFMiddleware
from app.core.rate_limit import RateLimitMiddleware

log = logging.getLogger(__name__)


def _configure_logging() -> None:
    """Configure application and access logging.

    The access logger gets its OWN handler rather than relying on the root one.
    Under gunicorn the root logger is configured by gunicorn and the worker's
    basicConfig is a no-op, so access lines silently vanish -- which is exactly
    how "the page was slow" becomes unanswerable in production.
    """
    level = getattr(logging, (settings.log_level or "INFO").upper(), logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")

    # ``logging.basicConfig`` is a no-op when the root logger already has a
    # handler, and under gunicorn it does. That is how an unhandled exception
    # became a 500 with no traceback anywhere: the handler that would have
    # logged it had nowhere to write. Attach a handler explicitly instead.
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        root.addHandler(handler)
    root.setLevel(level)

    access = logging.getLogger("metamorph.access")
    access.setLevel(level)
    if not access.handlers:
        access_handler = logging.StreamHandler()
        access_handler.setFormatter(formatter)
        access.addHandler(access_handler)
        # Keep the line once: without this it also propagates to the root
        # handler and appears twice under a plain uvicorn run.
        access.propagate = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown, replacing the deprecated ``on_event`` hooks.

    Startup is best-effort by design: a vector index that cannot be reached, or
    a discovery scheduler that fails to arm, must degrade the features that need
    them — not prevent the API from serving everything else.
    """
    _configure_logging()

    try:
        from app.database import init_db

        init_db()
    except Exception as exc:  # noqa: BLE001 - startup must not die on this
        log.error("Schema init failed: %s", exc)

    try:
        # A worker killed mid-job leaves its row saying "running" forever, and a UI
        # polling it spins on work nobody is doing. Every knowledge base is marked
        # at startup, but only rows this process ran: a Celery job is owned by the
        # broker and must be left for redelivery, not declared dead here.
        from app.models.sql.kb import KBInstance
        from app.services.kb.jobs import interrupt_stale
        from app.services.kb.session import control_session, instance_session

        control = control_session()
        try:
            instances = [
                row.id
                for row in control.query(KBInstance)
                .filter(KBInstance.database_name.isnot(None))
                .all()
            ]
        finally:
            control.close()
        interrupted = 0
        for instance_id in instances:
            try:
                with instance_session(instance_id) as (_local, db):
                    interrupted += interrupt_stale(instance_id, db)
            except Exception:  # noqa: BLE001 - one unreachable base must not stop boot
                continue
        if interrupted:
            log.warning("Marked %s interrupted job(s) as failed", interrupted)
    except Exception as exc:  # noqa: BLE001 - startup must not die on housekeeping
        log.info("Job housekeeping skipped: %s", exc)

    try:
        from app.services import auth_sessions

        created = auth_sessions.ensure_bootstrap_user()
        if created:
            log.warning(
                "Bootstrap administrator created: %s (change the password after signing in)",
                created.get("email"),
            )
    except Exception as exc:  # noqa: BLE001 - a missing admin must not stop the API
        log.error(
            "Bootstrap administrator not created (%s: %s). The API still serves "
            "the service credential; create the first user with "
            "POST /api/v1/auth/users using X-API-Key.",
            type(exc).__name__,
            exc,
        )

    try:
        from app.services import net_guard

        net_guard.validate_configuration()
    except Exception as exc:
        # An allowlist entry that can never be honoured is a configuration
        # error worth failing loudly for -- but only in production, where it
        # means the operator misunderstood the control.
        if settings.is_production:
            raise
        log.warning("Outbound policy warning: %s", exc)

    try:
        from app.services.kb.scheduler import start_scheduler

        start_scheduler()
    except Exception as exc:  # noqa: BLE001 - a timer must not block boot
        log.error("Discovery scheduler did not start: %s", exc)

    yield

    try:
        from app.services.kb.scheduler import stop_scheduler

        stop_scheduler()
    except Exception:  # noqa: BLE001
        pass


app = FastAPI(
    title=settings.project_name,
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs" if not settings.is_production else None,
    redoc_url=None,
)

# -- error contract -------------------------------------------------------
errors.install(app)

@app.middleware("http")
async def _refuse_oversized_bodies(request, call_next):
    """Answer 413 before the body is read, when it is declared too large.

    A FastAPI handler cannot do this: declaring `files: UploadFile` makes
    Starlette consume the whole multipart body *before* the handler runs, so a
    check inside it happens after the transfer it was meant to prevent. Measured
    badly: a 5 GB upload spent twelve minutes on the wire to reach a server that
    then refused it — and that refusal surfaced as a proxy 502.

    Content-Length is advisory and can be absent (a chunked upload), so this is a
    fast path, not the only guard: the upload endpoint also counts bytes as it
    streams and stops at the same limit.
    """
    if request.method in ("POST", "PUT", "PATCH"):
        declared = request.headers.get("content-length")
        if declared and declared.isdigit():
            from app.services.kb import uploads

            limit = uploads.MAX_REQUEST_BYTES
            if int(declared) > limit:
                return JSONResponse(
                    status_code=413,
                    content={
                        "code": "PAYLOAD_TOO_LARGE",
                        "detail": (
                            f"This upload is {int(declared) / (1024 ** 3):.2f} GB, over the "
                            f"{limit / (1024 ** 3):.2f} GB limit for one request. Split the "
                            "archive and upload it in parts, or raise "
                            "KB_UPLOAD_MAX_TOTAL_BYTES on the server."
                        ),
                        "limit_bytes": limit,
                        "declared_bytes": int(declared),
                    },
                )
    return await call_next(request)


# -- per-knowledge-base path prefixes -------------------------------------
# Added early so it wraps everything below: `/<slug>/api/...` is rewritten to
# the instance-scoped route before routing, and `/<slug>/mcp` is proxied to that
# instance's own server. Both are read from the control database by slug, so no
# configuration step is needed when an instance is created.
from app.api.instance_gateway import InstanceGateway  # noqa: E402  (needs app)

app.add_middleware(InstanceGateway)

# -- perimeter ------------------------------------------------------------
if settings.allowed_hosts and settings.allowed_hosts != ["*"]:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)

app.add_middleware(
    RequestContextMiddleware, trusted_proxies=settings.trusted_proxies
)
app.add_middleware(CSRFMiddleware)
app.add_middleware(
    RateLimitMiddleware,
    limit=settings.rate_limit_per_minute,
    auth_limit=settings.rate_limit_auth_per_minute,
    enabled=settings.rate_limit_enabled,
)

_cors_origins = settings.cors_origins or (
    # Local development serves the SPA from Vite on :3000/:5173 while the API is
    # on :8000, which is a genuine cross-origin request. Enumerated rather than
    # wildcarded so the credentialed cookie is legal.
    ["http://localhost:3000", "http://127.0.0.1:3000",
     "http://localhost:5173", "http://127.0.0.1:5173"]
    if not settings.is_production
    else []
)
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )


# Trailing-slash tolerance for API collections.
#
# Every collection endpoint is declared as "/x/" (router prefix + "/"), while
# the SPA calls "/api/v1/x" with no slash. Starlette normally answers that with
# a 307 to the slashed path, but the SPA is mounted at "/" and that mount
# matches every path before the redirect can resolve -- so /api/v1/teams,
# /api/v1/users, /api/v1/topics, etc. all answered 404 and the list pages came
# up empty. Rather than editing each router, normalise the path here: if p + "/"
# is a registered static route, rewrite to it before routing. Dynamic routes
# (paths containing "{") are left alone, and paths ending in "/" are untouched.
_API_COLLECTION_PATHS: set = set()


@app.middleware("http")
async def _accept_missing_trailing_slash(request, call_next):
    path = request.url.path
    if path.startswith("/api/") and not path.endswith("/"):
        if not _API_COLLECTION_PATHS:
            for route in app.router.routes:
                route_path = getattr(route, "path", None)
                if route_path and "{" not in route_path:
                    _API_COLLECTION_PATHS.add(route_path)
        candidate = path + "/"
        if candidate in _API_COLLECTION_PATHS:
            request.scope["path"] = candidate
    return await call_next(request)


# Registered last, which makes it the outermost layer, so a caller that went away
# is turned into a 499 before the exception reaches the server's own logger.
# Without it uvicorn prints "[ERROR] Exception in ASGI application" with a
# traceback for every asset a browser abandons mid-load, however our exception
# handler chooses to log it: Starlette's ServerErrorMiddleware re-raises after
# the handler responds.
app.add_middleware(errors.ClientDisconnectShield)



# -- MCP OAuth well-known documents (RFC 8414 / RFC 9728) -----------------
# The standards put these at the origin root, not under /api/v1, so they are
# registered here rather than in the auth router.
@app.get("/.well-known/oauth-authorization-server")
def _oauth_as_metadata():
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse

    from app.services import mcp_oauth

    if not mcp_oauth.configured():
        raise HTTPException(404, "OAuth is not configured")
    return JSONResponse(mcp_oauth.authorization_server_metadata())


@app.get("/.well-known/oauth-protected-resource")
def _oauth_resource_metadata(request):
    from fastapi.responses import JSONResponse

    from app.services import mcp_oauth

    resource = (os.getenv("MCP_RESOURCE_URI") or "").rstrip("/")
    if not resource:
        from fastapi import HTTPException

        raise HTTPException(404, "MCP resource URI is not configured")
    return JSONResponse(mcp_oauth.protected_resource_metadata(resource))


# -- routers --------------------------------------------------------------
from app.api.v1.endpoints import triplets  # noqa: E402
from app.api.v1.endpoints.agentic_content import router as agentic_content_router  # noqa: E402
from app.api.v1.endpoints.advanced_search import router as advanced_search_router  # noqa: E402
from app.api.v1.endpoints.analytics import router as analytics_router  # noqa: E402
from app.api.v1.endpoints.auth import router as auth_router  # noqa: E402
from app.api.v1.endpoints.block_preview import router as block_preview_router  # noqa: E402
from app.api.v1.endpoints.blocks_card import router as blocks_card_router  # noqa: E402
from app.api.v1.endpoints.crawler_settings import router as crawler_settings_router  # noqa: E402
from app.api.v1.endpoints.curation import router as curation_router  # noqa: E402
from app.api.v1.endpoints.delta_alerts import router as delta_alerts_router  # noqa: E402
from app.api.v1.endpoints.ingestion import router as ingestion_router  # noqa: E402
from app.api.v1.endpoints.kb import router as kb_router  # noqa: E402
from app.api.v1.endpoints.knowledge_cards import router as knowledge_cards_router  # noqa: E402
from app.api.v1.endpoints.knowledge_graph import router as knowledge_graph_router  # noqa: E402
from app.api.v1.endpoints.scraping import router as scraping_router  # noqa: E402
from app.api.v1.endpoints.sources import router as sources_router  # noqa: E402
from app.api.v1.endpoints.system import router as system_router  # noqa: E402
from app.api.v1.endpoints.team_members import router as team_members_router  # noqa: E402
from app.api.v1.endpoints.teams import router as teams_router  # noqa: E402
from app.api.v1.endpoints.templates import router as templates_router  # noqa: E402
from app.api.v1.endpoints.topics import router as topics_router  # noqa: E402
from app.api.v1.endpoints.triplet_extraction import router as triplet_extraction_router  # noqa: E402
from app.api.v1.endpoints.trust_routing import router as trust_routing_router  # noqa: E402
from app.api.v1.endpoints.users import router as users_router  # noqa: E402
from app.api.v1.endpoints.vector_store import router as vector_store_router  # noqa: E402
from app.api.v1.endpoints.website_topics import router as website_topics_router  # noqa: E402
from app.api.v1.endpoints.websites import router as websites_router  # noqa: E402

app.include_router(triplets.router, prefix="/api/v1/triplets")
app.include_router(ingestion_router, prefix="/api/v1/ingestion")
app.include_router(triplet_extraction_router, prefix="/api/v1/extraction")
app.include_router(curation_router, prefix="/api/v1/curation")
app.include_router(templates_router, prefix="/api/v1/templates")
app.include_router(vector_store_router, prefix="/api/v1/vector")
app.include_router(block_preview_router, prefix="/api/v1/blocks")
app.include_router(trust_routing_router, prefix="/api/v1/trust")
app.include_router(delta_alerts_router, prefix="/api/v1/alerts")
app.include_router(auth_router, prefix="/api/v1/auth")
app.include_router(blocks_card_router, prefix="/api/v1/blocks")

app.include_router(websites_router, prefix="/api/v1")
app.include_router(users_router, prefix="/api/v1")
app.include_router(topics_router, prefix="/api/v1")
app.include_router(team_members_router, prefix="/api/v1")
app.include_router(website_topics_router, prefix="/api/v1")
app.include_router(crawler_settings_router, prefix="/api/v1")
app.include_router(sources_router, prefix="/api/v1")
app.include_router(teams_router, prefix="/api/v1")
app.include_router(scraping_router, prefix="/api/v1")
app.include_router(kb_router, prefix="/api/v1")
app.include_router(system_router, prefix="/api/v1")
app.include_router(knowledge_graph_router, prefix="/api/v1")
app.include_router(knowledge_cards_router, prefix="/api/v1")
app.include_router(agentic_content_router, prefix="/api/v1")
app.include_router(advanced_search_router, prefix="/api/v1")
app.include_router(analytics_router, prefix="/api/v1")


# -- operations endpoints -------------------------------------------------
@app.get("/health")
def health_check():
    """Liveness probe, with a dependency summary.

    Registered at /health, not /. The SPA is mounted at "/" below, and a
    Starlette mount captures every path under it, so a health check at "/" would
    be dead code that answers index.html with a 200 no matter what the
    application is doing.
    """
    from app.services.vector_store import vector_store_service

    return {
        "status": "ok",
        "environment": settings.environment,
        "vector_store": "ready" if not vector_store_service.ensure_ready() else "degraded",
    }


@app.get("/config.js")
def runtime_config():
    """Deploy-time frontend configuration, without a rebuild.

    The SPA reads ``window.__METAMORPH_CONFIG__`` and falls back to its
    build-time defaults, so pointing an environment at a different API or MCP
    origin is an env change plus a restart.
    """
    import json

    payload = settings.public_config()
    body = (
        "window.__METAMORPH_CONFIG__ = "
        + json.dumps(payload)
        + ";\n"
    )
    return Response(
        content=body,
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


# -- SPA ------------------------------------------------------------------
class SPAStaticFiles(StaticFiles):
    """Serve the React bundle, falling back to index.html for client routes.

    StaticFiles(html=True) only maps a *directory* request to that directory's
    own index.html; it does not fall back to the SPA shell. The bundle uses
    BrowserRouter, so a refresh or a deep link such as /cards/123 answered 404
    even though the route is valid. Any unmatched non-API path now returns
    index.html so the client router can resolve it. Paths under /api are left
    alone, so a genuinely missing endpoint still reports 404 instead of handing
    the caller an HTML page with a 200.
    """

    async def get_response(self, path, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code == 404 and not (path == "api" or path.startswith("api/")):
                return await super().get_response("index.html", scope)
            raise


FRONTEND_BUILD_DIR = os.getenv("FRONTEND_BUILD_DIR", settings.frontend_build_dir)
if os.path.exists(FRONTEND_BUILD_DIR):
    app.mount(
        "/", SPAStaticFiles(directory=FRONTEND_BUILD_DIR, html=True), name="frontend"
    )
