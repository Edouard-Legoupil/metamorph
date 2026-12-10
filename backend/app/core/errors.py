"""RFC 9457 problem-details errors.

One error shape for the whole API. Before this module every endpoint raised
``HTTPException(detail="some string")``, so a client could not tell a
"document not found" from a "vector store unavailable" without parsing English,
and the SPA had to string-match to decide whether to show a toast or route to
login. A stable ``code`` plus a typed body fixes that once.

The media type is ``application/problem+json`` (RFC 9457). The members are the
standard ones plus two extensions this deployment needs: ``request_id`` (so a
user can quote one line and an operator can find the whole request) and
``errors`` (per-field validation failures).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger(__name__)

PROBLEM_MEDIA_TYPE = "application/problem+json"

# Machine-readable codes. Adding one is additive; renaming one is a breaking
# API change, so they are named after the condition, not the route.
CODES = {
    "unauthorized": "AUTH_REQUIRED",
    "forbidden": "FORBIDDEN",
    "not_found": "NOT_FOUND",
    "conflict": "CONFLICT",
    "rate_limited": "RATE_LIMITED",
    "validation_error": "VALIDATION_ERROR",
    "unavailable": "DEPENDENCY_UNAVAILABLE",
    "internal_error": "INTERNAL_ERROR",
}

# Default human title per HTTP status.
_TITLES = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    409: "Conflict",
    422: "Unprocessable Content",
    429: "Too Many Requests",
    500: "Internal Server Error",
    503: "Service Unavailable",
}

_DEFAULT_CODE = {
    400: "VALIDATION_ERROR",
    401: CODES["unauthorized"],
    403: CODES["forbidden"],
    404: CODES["not_found"],
    409: CODES["conflict"],
    422: CODES["validation_error"],
    429: CODES["rate_limited"],
    500: CODES["internal_error"],
    503: CODES["unavailable"],
}


class ProblemError(Exception):
    """A deliberate, client-facing failure.

    Endpoints raise this instead of ``HTTPException`` when they want a specific
    ``code``; the handler renders it identically to an ``HTTPException``.
    """

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        code: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.code = code or _DEFAULT_CODE.get(status_code, CODES["internal_error"])
        self.extra = extra or {}
        self.headers = headers or {}


def problem_body(
    *,
    status: int,
    detail: str,
    code: str,
    request: Optional[Request] = None,
    errors: Optional[List[Dict[str, Any]]] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    request_id = None
    instance = None
    if request is not None:
        request_id = getattr(request.state, "request_id", None)
        instance = request.url.path
    body: Dict[str, Any] = {
        "type": "about:blank",
        "title": _TITLES.get(status, "Error"),
        "status": status,
        "detail": detail,
        "code": code,
    }
    if instance:
        body["instance"] = instance
    if request_id:
        body["request_id"] = request_id
    if errors:
        body["errors"] = errors
    for key, value in (extra or {}).items():
        body.setdefault(key, value)
    return body


def problem_response(
    *,
    status: int,
    detail: str,
    code: Optional[str] = None,
    request: Optional[Request] = None,
    errors: Optional[List[Dict[str, Any]]] = None,
    extra: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        media_type=PROBLEM_MEDIA_TYPE,
        content=problem_body(
            status=status,
            detail=detail,
            code=code or _DEFAULT_CODE.get(status, CODES["internal_error"]),
            request=request,
            errors=errors,
            extra=extra,
        ),
        headers=headers,
    )


def install(app: FastAPI) -> None:
    """Register the handlers. Called once from app.main."""

    # Knowledge-base session errors are raised deep inside service calls, so
    # they are mapped here rather than in each of the ~60 instance routes: a bad
    # instance id is a 404, an instance whose database is gone is a 503, and
    # neither should surface as "internal error".
    from app.services.kb.session import InstanceNotFound, InstanceUnavailable

    @app.exception_handler(InstanceNotFound)
    async def _instance_missing(request: Request, exc: InstanceNotFound) -> JSONResponse:
        return problem_response(
            status=404, detail=str(exc), code=CODES["not_found"], request=request
        )

    @app.exception_handler(InstanceUnavailable)
    async def _instance_unavailable(
        request: Request, exc: InstanceUnavailable
    ) -> JSONResponse:
        return problem_response(
            status=503,
            detail=str(exc),
            code=CODES["unavailable"],
            request=request,
        )

    @app.exception_handler(ProblemError)
    async def _problem(request: Request, exc: ProblemError) -> JSONResponse:
        return problem_response(
            status=exc.status_code,
            detail=exc.detail,
            code=exc.code,
            request=request,
            extra=exc.extra,
            headers=exc.headers,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # A middleware (rate limiter, auth) may set a specific code on the
        # exception's headers; honour it without inventing one.
        code = getattr(exc, "problem_code", None) or _DEFAULT_CODE.get(
            exc.status_code, "HTTP_ERROR"
        )
        return problem_response(
            status=exc.status_code,
            detail=str(exc.detail),
            code=code,
            request=request,
            headers=dict(getattr(exc, "headers", None) or {}),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = []
        for item in exc.errors():
            location = ".".join(str(part) for part in item.get("loc", ()) if part != "body")
            errors.append(
                {
                    "field": location or "(body)",
                    "message": item.get("msg", "invalid value"),
                    "type": item.get("type", "value_error"),
                }
            )
        return problem_response(
            status=422,
            detail="The request body or parameters are invalid.",
            code=CODES["validation_error"],
            request=request,
            errors=errors,
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        # Log with the exception; return without it. An internal message is an
        # information leak (connection strings, file paths), and the request id
        # is what lets an operator correlate the two.
        log.exception(
            "unhandled error on %s %s", request.method, request.url.path, exc_info=exc
        )
        return problem_response(
            status=500,
            detail="An internal error occurred. Quote the request id when reporting it.",
            code=CODES["internal_error"],
            request=request,
        )
