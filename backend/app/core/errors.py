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

import asyncio
import logging
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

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


# nginx's non-standard "client closed request". Returned when the caller has
# already gone: nothing will read the body, but the status distinguishes it in a
# log from a 500 the server actually produced.
STATUS_CLIENT_CLOSED = 499


def _client_disconnected(exc: BaseException) -> bool:
    """Whether this exception is a caller that left, not an application fault.

    Starlette's ``BaseHTTPMiddleware`` raises ``RuntimeError("No response
    returned.")`` when the downstream app never produced a response and never
    raised — which is what a client disconnect looks like from inside. The server
    then reported it as an unhandled error, with a full traceback, for every font
    or image a browser abandoned mid-load. Twenty of those in one restart buried
    the errors that mattered.

    The check walks the cause chain and any exception group, because the
    disconnect arrives wrapped: ``ExceptionGroup(TaskGroup) → RuntimeError``.
    """
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, asyncio.CancelledError):
            return True
        # Deliberately not ConnectionError. A connection failure to the embedding
        # server, the database or a crawled host is an error this system must
        # report; only the middleware's "no response" and uvicorn's own
        # disconnect signal mean the caller left. Conflating the two would hide a
        # real dependency failure behind a debug line.
        # uvicorn's own signal, and starlette.requests.ClientDisconnect.
        if type(current).__name__ in {"ClientDisconnect", "ClientDisconnected"}:
            return True
        if isinstance(current, RuntimeError) and "No response returned" in str(current):
            return True
        stack.extend(getattr(current, "exceptions", ()) or ())
        cause = current.__cause__ or current.__context__
        if cause is not None:
            stack.append(cause)
    return False


class ClientDisconnectShield:
    """Return a response for a request whose caller has already gone.

    Three middlewares here subclass ``BaseHTTPMiddleware``, which raises
    ``RuntimeError("No response returned.")`` when the inner app finished without
    sending a response — which is what a client disconnect looks like from
    inside. Starlette's ``ServerErrorMiddleware`` calls the registered handler and
    then **re-raises** so the server can log it, so uvicorn printed
    ``[ERROR] Exception in ASGI application`` with a traceback for every font a
    browser abandoned mid-load, however our handler chose to log it.

    This middleware is registered outermost, so the exception is caught before it
    reaches the server and nothing is logged at ERROR. It is deliberately
    narrow: anything that is not a client disconnect is re-raised untouched.
    """

    def __init__(self, app) -> None:  # noqa: ANN001 - ASGI callable
        self.app = app

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def guarded_send(message):  # noqa: ANN001
            nonlocal started
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, guarded_send)
        except BaseException as exc:  # noqa: BLE001 - re-raised unless a disconnect
            if not _client_disconnected(exc):
                raise
            log.info(
                "client disconnected before the response was sent: %s %s",
                scope.get("method"),
                scope.get("path"),
            )
            if started:
                # Headers are already out; there is nothing to send and nobody
                # to send it to. Returning is the whole response.
                return
            try:
                await send(
                    {
                        "type": "http.response.start",
                        "status": STATUS_CLIENT_CLOSED,
                        "headers": [],
                    }
                )
                await send({"type": "http.response.body", "body": b""})
            except Exception:  # noqa: BLE001 - the peer is gone; the write fails
                return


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
        # A caller that went away is not an application error. Logged as one line
        # without a traceback, at INFO: it is worth seeing that a request was
        # abandoned, and it must not look like a failure. The traceback was the
        # problem — it made 20 abandoned font loads indistinguishable from a bug.
        if _client_disconnected(exc):
            log.info(
                "client disconnected before the response was sent: %s %s",
                request.method,
                request.url.path,
            )
            return Response(status_code=STATUS_CLIENT_CLOSED)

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
