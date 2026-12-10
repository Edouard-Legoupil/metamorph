"""Request correlation, structured logging and the client-IP policy.

Three small concerns that every request depends on, kept together because they
share the same middleware chain:

* **Request id** — honoured from ``X-Request-ID`` when it looks like an id, else
  generated. Returned on the response and embedded in every problem-detail body
  and every log line for the request.
* **Access log** — one structured line per request with method, path, status,
  duration and the principal when there is one. A line per request is what makes
  "the page was slow" or "who deleted that" answerable.
* **Client IP** — the address used for rate limiting and audit. ``X-Forwarded-For``
  is honoured ONLY when the peer is a trusted proxy, because otherwise any client
  can forge its own bucket key and defeat per-IP limits.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import time
import uuid
from typing import Iterable, Optional

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

log = logging.getLogger("metamorph.access")

REQUEST_ID_HEADER = "X-Request-ID"
# Conservative: an id we echo back ends up in logs and headers, so anything with
# whitespace, control characters or excessive length is replaced, not trusted.
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


def _client_ip(request: Request, trusted_networks: Iterable) -> str:
    peer = request.client.host if request.client else "unknown"
    if not _is_trusted(peer, trusted_networks):
        return peer
    forwarded = request.headers.get("x-forwarded-for") or ""
    if forwarded:
        # The left-most entry is the original client; the rest are proxies.
        candidate = forwarded.split(",")[0].strip()
        if _valid_ip(candidate):
            return candidate
    real = request.headers.get("x-real-ip")
    if real and _valid_ip(real.strip()):
        return real.strip()
    return peer


def _valid_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _is_trusted(peer: str, networks: Iterable) -> bool:
    if not networks:
        return False
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    for network in networks:
        try:
            if address in ipaddress.ip_network(network, strict=False):
                return True
        except ValueError:
            continue
    return False


def trusted_networks(raw: Iterable[str]) -> list:
    """Parse CIDR strings, dropping invalid entries with a warning."""
    out = []
    for value in raw or []:
        try:
            out.append(ipaddress.ip_network(value, strict=False))
        except ValueError:
            log.warning("ignoring invalid trusted proxy CIDR %r", value)
    return out


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Assign the request id, resolve the client IP, log one line per request."""

    def __init__(self, app, *, trusted_proxies: Optional[Iterable[str]] = None):
        super().__init__(app)
        self.networks = trusted_networks(trusted_proxies or [])

    async def dispatch(self, request: Request, call_next):
        incoming = request.headers.get(REQUEST_ID_HEADER, "")
        request_id = incoming if _REQUEST_ID_RE.match(incoming or "") else uuid.uuid4().hex
        request.state.request_id = request_id
        request.state.client_ip = _client_ip(request, self.networks)

        started = time.perf_counter()
        try:
            response: Response = await call_next(request)
        except Exception:
            elapsed_ms = (time.perf_counter() - started) * 1000
            log.exception(
                "request failed",
                extra={
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "client_ip": request.state.client_ip,
                    "duration_ms": round(elapsed_ms, 1),
                },
            )
            raise

        elapsed_ms = (time.perf_counter() - started) * 1000
        response.headers[REQUEST_ID_HEADER] = request_id
        principal = getattr(request.state, "principal", None)
        actor = getattr(principal, "label", None) if principal is not None else None
        log.info(
            "%s %s %s",
            request.method,
            request.url.path,
            response.status_code,
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "client_ip": request.state.client_ip,
                "duration_ms": round(elapsed_ms, 1),
                **({"actor": actor} if actor else {}),
            },
        )
        return response
