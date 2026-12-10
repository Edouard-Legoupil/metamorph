"""CSRF defence for cookie-authenticated requests (double submit).

A signed session cookie is sent automatically by the browser on a cross-site
POST, so a state-changing endpoint that trusts the cookie alone is forgeable. The
standard cheap defence: a second, JS-readable cookie whose value the client must
echo in a header. An attacker's page can make the browser send the cookie but
cannot read it, so it cannot set the header.

Only cookie-authenticated requests are affected. A request with an ``X-API-Key``
is a machine client that no browser attached a cookie to, and it is exempt — which
is what keeps every existing integration working.
"""

from __future__ import annotations

import hmac
import logging
import secrets

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.core import errors
from app.core.config import settings

log = logging.getLogger(__name__)

CSRF_COOKIE = "metamorph_csrf"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}

# Paths that legitimately have no token yet (sign-in) or are not browser calls.
_EXEMPT_PREFIXES = (
    "/api/v1/auth/session",
    "/api/v1/auth/login",
    "/api/v1/auth/verify",
    "/mcp",
    "/oauth2",
    "/.well-known",
    "/config.js",
    "/health",
)


def issue_token(response) -> str:
    """Set a fresh CSRF cookie and return its value."""
    token = secrets.token_urlsafe(32)
    response.set_cookie(
        CSRF_COOKIE,
        token,
        httponly=False,  # the client must read it to echo it back
        samesite="lax",
        secure=False,  # set True behind TLS by the deployment's proxy config
        path="/",
    )
    return token


class CSRFMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method in SAFE_METHODS:
            return await call_next(request)
        path = request.url.path
        if any(path.startswith(prefix) for prefix in _EXEMPT_PREFIXES):
            return await call_next(request)
        # An API-key client is not a browser and carries no ambient cookie.
        if request.headers.get("x-api-key"):
            return await call_next(request)
        if not request.cookies.get(settings.session_cookie_name):
            return await call_next(request)  # unauthenticated; auth will 401

        cookie = request.cookies.get(CSRF_COOKIE) or ""
        header = request.headers.get(CSRF_HEADER) or ""
        if not cookie or not header or not hmac.compare_digest(cookie, header):
            return JSONResponse(
                status_code=403,
                media_type=errors.PROBLEM_MEDIA_TYPE,
                content=errors.problem_body(
                    status=403,
                    detail=(
                        "CSRF token missing or invalid. Send the "
                        f"{CSRF_COOKIE} cookie's value in the {CSRF_HEADER} header."
                    ),
                    code=errors.CODES["forbidden"],
                    request=request,
                ),
            )
        return await call_next(request)


def install(app) -> None:
    app.add_middleware(CSRFMiddleware)
