"""Limit the size and rate of the OAuth requests that write state before sign-in.

The FastMCP RateLimitingMiddleware added in ``create_server()`` is MCP-message
middleware and never sees plain HTTP OAuth routes. Some of those routes write
to OIDC_STORAGE_PATH for a caller who has not signed in: registration (one
file per unique metadata set), authorize (a transaction) and the consent page
(a CSRF token per render). FastMCP sets no request size limit on them.

Each request's body and query string are capped, then each route's rate, with
one process-wide bucket per route and no client IPs. Together these bound how
fast anonymous callers can fill the volume, not how full it can get: a stored
record is several times the size of its request, and registrations never expire.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping

from mcp.server.transport_security import RequestBodyLimitMiddleware

from mcp_kubecost.config.oidc import OAUTH_PREFIX

logger = logging.getLogger(__name__)

_OAUTH_GLOBAL_PER_MINUTE = 120
_OAUTH_GLOBAL_BURST = 60
# Real registrations and sign-ins are a few KiB at most.
_OAUTH_MAX_BODY_BYTES = 16 * 1024
_OAUTH_MAX_QUERY_BYTES = 8 * 1024
_REGISTER_PATH = f"{OAUTH_PREFIX}/register"
_AUTHORIZE_PATH = f"{OAUTH_PREFIX}/authorize"
_CONSENT_PATH = f"{OAUTH_PREFIX}/consent"
# The methods that write. Starlette also serves HEAD wherever it serves GET, and
# these handlers treat it like any other request. A consent POST only updates the
# transaction an earlier request created.
_LIMITED_METHODS = {
    _REGISTER_PATH: frozenset({"POST"}),
    _AUTHORIZE_PATH: frozenset({"GET", "HEAD", "POST"}),
    _CONSENT_PATH: frozenset({"GET", "HEAD"}),
}


class _TokenBucket:
    """Token bucket with fractional refill. ``tokens`` starts full."""

    __slots__ = ("capacity", "last", "rate", "tokens")

    def __init__(self, *, per_minute: float, burst: int, now: float) -> None:
        self.rate = per_minute / 60.0
        self.capacity = float(burst)
        self.tokens = float(burst)
        self.last = now

    def refill(self, now: float) -> None:
        self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rate)
        self.last = now

    def consume(self) -> None:
        self.tokens -= 1.0


class _RateLimiter:
    """One process-wide token bucket."""

    def __init__(
        self,
        *,
        global_per_minute: float = _OAUTH_GLOBAL_PER_MINUTE,
        global_burst: int = _OAUTH_GLOBAL_BURST,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._global = _TokenBucket(per_minute=global_per_minute, burst=global_burst, now=clock())

    def allow(self) -> bool:
        self._global.refill(self._clock())
        if self._global.tokens < 1.0:
            return False
        self._global.consume()
        return True


def _new_limiters(clock: Callable[[], float] = time.monotonic) -> dict[str, _RateLimiter]:
    """One bucket per route, so a flood of one leaves the others' budgets alone."""
    return {path: _RateLimiter(clock=clock) for path in _LIMITED_METHODS}


_oauth_limiters = _new_limiters()


def _error_body(error: str, description: str) -> bytes:
    return json.dumps({"error": error, "error_description": description}).encode()


_RATE_LIMITED_BODY = _error_body("rate_limited", "Too many sign-in requests; retry after 60 seconds")
_QUERY_TOO_LONG_BODY = _error_body("uri_too_long", "The query string is too long")


async def _send_error(send, status: int, body: bytes, *headers: tuple[bytes, bytes]) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), *headers],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


class OAuthLimitMiddleware:
    """ASGI middleware that limits request size and rate on the OAuth routes that write state."""

    def __init__(self, app, limiters: Mapping[str, _RateLimiter] | None = None) -> None:
        self._app = app
        self._limiters = limiters or _oauth_limiters
        # Size is checked first, so a refused request does not use up the rate budget.
        self._body_capped = RequestBodyLimitMiddleware(self._rate_limited, _OAUTH_MAX_BODY_BYTES)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["path"] not in _LIMITED_METHODS:
            await self._app(scope, receive, send)
        elif len(scope["query_string"]) > _OAUTH_MAX_QUERY_BYTES:
            logger.warning("Refused %s %s: query string too long", scope["method"], scope["path"])
            await _send_error(send, 414, _QUERY_TOO_LONG_BODY)
        else:
            await self._body_capped(scope, receive, send)

    async def _rate_limited(self, scope, receive, send) -> None:
        method, path = scope["method"], scope["path"]
        if method in _LIMITED_METHODS[path] and not self._limiters[path].allow():
            logger.warning("Rate-limited %s %s", method, path)
            await _send_error(send, 429, _RATE_LIMITED_BODY, (b"retry-after", b"60"))
            return
        await self._app(scope, receive, send)
