"""In-process rate limiting for the API surface.

The limit is per client IP over a one-minute sliding window, held in a bounded
LRU of buckets. That is enough for one API process (this deployment runs two
gunicorn workers, each with its own counter, so the effective limit is up to
2×N) — and deliberately not a distributed limiter: introducing Redis or a
shared table to make the limit exact would add a dependency for a control whose
purpose is to blunt accidental abuse and credential stuffing, not to bill.

Two properties matter and are tested:

* ``X-Forwarded-For`` is honoured only for a trusted proxy (see
  ``observability._client_ip``); otherwise any client could mint its own bucket.
* The limit answers ``429`` with ``Retry-After`` and a ``RATE_LIMITED`` problem
  code, so a client can back off instead of retrying blindly.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional, Tuple

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.core import errors


@dataclass
class _Bucket:
    window_start: float
    count: int


class SlidingWindowLimiter:
    """A per-key, fixed-window counter with an LRU bound."""

    def __init__(self, limit: int, window_seconds: float = 60.0, max_keys: int = 20_000):
        self.limit = limit
        self.window = window_seconds
        self.max_keys = max_keys
        self._buckets: "OrderedDict[str, _Bucket]" = OrderedDict()
        self._lock = threading.Lock()

    def hit(self, key: str, now: Optional[float] = None) -> Tuple[bool, int, float]:
        """Record one request. Returns (allowed, remaining, retry_after_seconds)."""
        now = time.monotonic() if now is None else now
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None or now - bucket.window_start >= self.window:
                bucket = _Bucket(window_start=now, count=0)
            bucket.count += 1
            self._buckets[key] = bucket
            self._buckets.move_to_end(key)
            while len(self._buckets) > self.max_keys:
                self._buckets.popitem(last=False)

            retry_after = max(0.0, self.window - (now - bucket.window_start))
            if bucket.count > self.limit:
                return False, 0, retry_after
            return True, self.limit - bucket.count, retry_after

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Apply the limiter to ``/api`` and ``/mcp`` paths, never to health."""

    EXEMPT_PREFIXES = ("/health", "/ping", "/config.js", "/docs", "/openapi.json", "/redoc")

    def __init__(self, app, *, limit: int = 600, auth_limit: int = 60, enabled: bool = True):
        super().__init__(app)
        self.enabled = enabled
        self.limiter = SlidingWindowLimiter(limit)
        self.auth_limiter = SlidingWindowLimiter(auth_limit)

    async def dispatch(self, request: Request, call_next):
        if not self.enabled or request.method == "OPTIONS":
            return await call_next(request)
        path = request.url.path
        if any(path.startswith(prefix) for prefix in self.EXEMPT_PREFIXES):
            return await call_next(request)
        if not (path.startswith("/api") or path.startswith("/mcp")):
            return await call_next(request)

        client_ip = getattr(request.state, "client_ip", None) or (
            request.client.host if request.client else "unknown"
        )
        limiter = self.auth_limiter if path.startswith("/api/v1/auth") else self.limiter
        allowed, remaining, retry_after = limiter.hit(client_ip)
        if not allowed:
            return JSONResponse(
                status_code=429,
                media_type=errors.PROBLEM_MEDIA_TYPE,
                content=errors.problem_body(
                    status=429,
                    detail="Too many requests. Retry after the interval in Retry-After.",
                    code=errors.CODES["rate_limited"],
                    request=request,
                    extra={"retry_after_seconds": round(retry_after, 1)},
                ),
                headers={
                    "Retry-After": str(max(1, int(retry_after))),
                    "X-RateLimit-Limit": str(limiter.limit),
                    "X-RateLimit-Remaining": "0",
                },
            )

        response = await call_next(request)
        response.headers.setdefault("X-RateLimit-Limit", str(limiter.limit))
        response.headers.setdefault("X-RateLimit-Remaining", str(remaining))
        return response
