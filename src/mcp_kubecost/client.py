"""HTTP client for the Kubecost V3 API."""

from __future__ import annotations

import asyncio
import logging
import random
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx
import truststore

from mcp_kubecost.auth import KUBECOST_API_KEY_HEADER, resolve_api_key
from mcp_kubecost.config.settings import get_settings
from mcp_kubecost.errors import ConfigError, ErrorCode, ToolError

logger = logging.getLogger(__name__)

# Retry these status codes; 4xx (except 429) fail immediately.
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_BACKOFF_BASE_SECONDS = 0.25
_BACKOFF_CAP_SECONDS = 2.0
_RETRY_AFTER_CAP_SECONDS = 30.0

_http_client: httpx.AsyncClient | None = None


def _resolve_verify(ssl_verify: bool | str) -> ssl.SSLContext | bool | str:
    """Turn ``settings.ssl_verify`` into the value ``httpx`` should verify against.

    ``True`` means "verify normally", and this resolves that to the **operating
    system** trust store rather than ``httpx``'s bundled certifi PEM. That is what
    FastMCP's own ``httpx2`` client does for OIDC discovery
    (``httpx2/_config.py``: ``truststore.SSLContext`` when neither
    ``SSL_CERT_FILE`` nor ``SSL_CERT_DIR`` is set), so both of this server's TLS
    paths now anchor on the same certificates. A private CA installed into the
    container's trust store — see ``global.updateCaTrust`` in the Helm chart —
    therefore covers Kubecost as well as the identity provider, *on top of* the
    public roots rather than instead of them.

    ``truststore`` defers to OpenSSL's own defaults on Linux, so ``SSL_CERT_FILE``
    and ``SSL_CERT_DIR`` keep working here exactly as they do for ``httpx2``.

    The other two cases pass straight through: ``SSL_CA_BUNDLE`` resolves to a path
    string, which is a deliberately narrow override that trusts that one bundle and
    nothing else, and ``False`` disables verification.
    """
    if ssl_verify is True:
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return ssl_verify


def start_http_client() -> httpx.AsyncClient:
    """Create the process-wide Kubecost HTTP client if needed.

    Deliberately synchronous and lock-free. There is no ``await`` between the
    ``is_closed`` check and the assignment below — ``get_settings()`` is a cached
    sync call and ``httpx.AsyncClient()`` construction is sync — so within one
    event loop no other coroutine can run in that window and no duplicate client
    can leak. The check-then-create is already atomic under cooperative
    scheduling.

    Do not "fix" this with an ``asyncio.Lock``. A module-level lock binds itself
    to the first event loop that *contends* on it and then raises
    ``RuntimeError: ... is bound to a different event loop`` on any later loop —
    silently fine as long as nothing contends on it, which makes it a latent
    failure rather than an obvious one. ``tests/conftest.py`` resets this client
    per test, so the suite already runs across many event loops and would
    eventually trip exactly that. A lock would also have to be acquired by
    ``close_http_client()`` to mean anything.

    If cross-*thread* safety is ever genuinely required (more than one event loop
    in a process), ``asyncio.Lock`` is the wrong primitive — it is not
    thread-safe. Reach for ``threading.Lock`` and revisit ``close_http_client()``
    at the same time.
    """
    global _http_client
    if _http_client is None or _http_client.is_closed:
        settings = get_settings()
        _http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.request_timeout_seconds, connect=10.0, write=10.0, pool=10.0),
            verify=_resolve_verify(settings.ssl_verify),
            # Callers with different keys share this client, so a stored session cookie
            # would send one caller's session with another's request. Accept none.
            cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
        )
    return _http_client


async def close_http_client() -> None:
    """Close and clear the process-wide Kubecost HTTP client."""
    global _http_client
    client, _http_client = _http_client, None
    if client is not None and not client.is_closed:
        await client.aclose()


@asynccontextmanager
async def kubecost_client_lifespan(_server: object) -> AsyncIterator[dict[str, httpx.AsyncClient]]:
    """Own the shared HTTP client's startup and shutdown with FastMCP."""
    client = start_http_client()
    try:
        yield {"kubecost_http_client": client}
    finally:
        await close_http_client()


# Cap so a verbose upstream page cannot blow up the MCP error line.
_MAX_UPSTREAM_BODY_CHARS = 300


class KubecostClientError(Exception):
    """Raised when the Kubecost API returns an error."""

    def __init__(self, status_code: int, message: str, url: str, path: str):
        self.status_code = status_code
        self.message = message
        self.url = url
        self.path = path
        super().__init__(f"HTTP {status_code} from {url}: {message}")

    @property
    def redacted_url(self) -> str:
        """URL with the configured base URL replaced by a placeholder, for user-facing messages."""
        return f"https://YOUR_KUBECOST_URL{self.path}"

    def safe_upstream_message(self) -> str:
        """Return a truncated, single-line copy of the Kubecost response body.

        HTML error pages are dropped so a reverse-proxy splash page does not
        become the MCP error text. Product messages (plain text or JSON) are kept.
        """
        text = (self.message or "").strip()
        if not text:
            return ""
        lowered = text[:80].lower()
        if lowered.startswith("<!") or lowered.startswith("<html"):
            return ""
        text = " ".join(text.split())
        if len(text) > _MAX_UPSTREAM_BODY_CHARS:
            return text[: _MAX_UPSTREAM_BODY_CHARS - 3] + "..."
        return text

    def to_tool_error(self) -> ToolError:
        """Convert to a structured ToolError for LLM consumption."""
        detail = self.safe_upstream_message()
        if self.status_code == 401:
            return ToolError(
                code=ErrorCode.AUTHENTICATION_FAILED,
                message="Authentication failed. The API key is invalid or expired.",
                retryable=False,
                suggested_action=(
                    "Verify the X-API-KEY sent with the request, or that KUBECOST_API_KEY "
                    "is correctly configured on the server."
                ),
                context={"status_code": self.status_code},
            )
        elif self.status_code == 403:
            return ToolError(
                code=ErrorCode.PERMISSION_DENIED,
                message=f"Permission denied for this resource: {self.redacted_url}",
                retryable=False,
                suggested_action="When using Kubecost Enterprise with SSO enabled, see this guide: https://github.com/kubecost/mcp-kubecost/tree/main/docs/auth",
                context={"status_code": self.status_code, "url": self.redacted_url},
            )
        elif self.status_code == 404:
            return ToolError(
                code=ErrorCode.NOT_FOUND,
                message=f"Resource not found: {self.redacted_url}",
                retryable=False,
                suggested_action="Verify the resource ID or path is correct. Use a list tool to find valid IDs.",
                context={"status_code": self.status_code, "url": self.redacted_url},
            )
        elif self.status_code == 402:
            message = (
                "Kubecost rejected this query because it requires an Enterprise license "
                "or exceeds the allowed time window for this installation."
            )
            if detail:
                message = f"{message} Kubecost response: {detail}"
            return ToolError(
                code=ErrorCode.INVALID_INPUT,
                message=message,
                retryable=False,
                suggested_action=(
                    "Retry with a shorter window matching the maximum Kubecost reported, "
                    "or upgrade to Kubecost Enterprise for longer history."
                ),
                context={"status_code": self.status_code, "raw_message": detail},
            )
        elif self.status_code == 429:
            return ToolError(
                code=ErrorCode.RATE_LIMITED,
                message="Rate limit exceeded for the Kubecost API.",
                retryable=True,
                suggested_action="Wait 30 seconds and retry the request.",
                context={"status_code": self.status_code, "retry_after_seconds": 30},
            )
        elif self.status_code >= 500:
            return ToolError(
                code=ErrorCode.UPSTREAM_TIMEOUT,
                message=f"Kubecost API returned server error ({self.status_code}).",
                retryable=True,
                suggested_action="Retry the request after a brief delay.",
                context={"status_code": self.status_code, "retry_after_seconds": 10},
            )
        else:
            message = f"Unexpected error from Kubecost API: HTTP {self.status_code}"
            if detail:
                message = f"{message}. Kubecost response: {detail}"
            return ToolError(
                code=ErrorCode.DATA_UNAVAILABLE,
                message=message,
                retryable=False,
                suggested_action="Review the error details and adjust the request parameters.",
                context={"status_code": self.status_code, "raw_message": detail},
            )


_NO_BASE_URL_MESSAGE = (
    "KUBECOST_BASE_URL is not set, so there is no Kubecost endpoint to call. "
    "Set it to your Kubecost URL, or — if this server is embedded in a host "
    "application — have the host install its transport with "
    "client.set_http_backend() before registering the tools."
)


def require_direct_transport_config() -> None:
    """Fail fast when the built-in transport is the one that will be used.

    ``KUBECOST_BASE_URL`` is optional in settings because an embedding host can
    replace the transport entirely via :func:`set_http_backend`. A standalone
    server has no such host, so it must still validate the URL at startup rather
    than surfacing the misconfiguration as a per-tool error later.
    """
    if _backend_get is not None and _backend_post is not None:
        return
    if get_settings().kubecost_base_url is None:
        raise ConfigError(_NO_BASE_URL_MESSAGE)


def _get_base_url() -> str:
    """Return the Kubecost base URL from settings."""
    base_url = get_settings().kubecost_base_url
    if base_url is None:
        raise ConfigError(_NO_BASE_URL_MESSAGE)
    logger.debug(f"Base URL: {base_url}")
    return base_url


def _build_headers() -> dict[str, str]:
    """Return outbound request headers, including the API key when one resolves.

    The key comes from the caller's ``X-API-KEY`` header when present, else
    from ``KUBECOST_API_KEY``. See :mod:`mcp_kubecost.auth`.
    """
    headers = {"User-Agent": "Kubecost-MCPServer"}
    api_key = resolve_api_key()
    if api_key:
        headers[KUBECOST_API_KEY_HEADER] = api_key
    return headers


def _retry_delay(response: httpx.Response | None, attempt: int) -> float:
    """Return a bounded server-directed delay or full-jitter backoff."""
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=UTC)
                    delay = (retry_at - datetime.now(UTC)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    delay = -1.0
            if delay >= 0:
                return min(delay, _RETRY_AFTER_CAP_SECONDS)

    maximum = min(_BACKOFF_CAP_SECONDS, _BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)))
    return random.uniform(0.0, maximum)


async def _request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    """Send one HTTP request, safely retrying idempotent GET requests."""
    settings = get_settings()
    url = f"{_get_base_url()}{path}"
    headers = _build_headers() if headers is None else headers
    retryable_method = method.upper() == "GET"
    attempts = 1 + settings.retry_count if retryable_method else 1

    client = start_http_client()
    for attempt in range(1, attempts + 1):
        response: httpx.Response | None = None
        try:
            response = await client.request(
                method,
                url,
                params=params,
                headers=headers,
                json=json,
            )
        except httpx.TransportError:
            if attempt >= attempts:
                raise
            delay = _retry_delay(None, attempt)
            logger.warning(
                "Kubecost %s %s transport error on attempt %s/%s; retrying in %.2fs",
                method,
                path,
                attempt,
                attempts,
                delay,
            )
            await asyncio.sleep(delay)
            continue

        if response.status_code >= 400:
            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < attempts:
                delay = _retry_delay(response, attempt)
                logger.warning(
                    "Kubecost %s %s returned HTTP %s on attempt %s/%s; retrying in %.2fs",
                    method,
                    path,
                    response.status_code,
                    attempt,
                    attempts,
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            raise KubecostClientError(
                status_code=response.status_code,
                message=response.text,
                url=url,
                path=path,
            )

        try:
            return response.json()
        except Exception as exc:
            logger.error(
                "Failed to parse JSON response from %s (status=%s, body=%r): %s",
                str(response.url),
                response.status_code,
                response.text[:500],
                exc,
            )
            raise

    raise RuntimeError("unreachable: retry loop exited without return or raise")


# ---------------------------------------------------------------------------
# Injectable HTTP backend
# ---------------------------------------------------------------------------
#
# An embedding application can route every Kubecost API call through its own
# HTTP stack — its own authentication, base URL, tracing and connection pool —
# by installing a backend here.
#
# ``mcp_kubecost.tools._common`` does ``from mcp_kubecost.client import get, post``
# at import time, so it holds direct references to these two function objects.
# The indirection therefore has to live *inside* ``get`` and ``post``: rebinding
# the module attributes would never reach a caller that already imported them.

HttpGetBackend = Callable[[str, "dict[str, Any] | None"], Awaitable[Any]]
HttpPostBackend = Callable[[str, "dict[str, Any] | None", "dict[str, Any] | None"], Awaitable[Any]]

_backend_get: HttpGetBackend | None = None
_backend_post: HttpPostBackend | None = None


def set_http_backend(get_fn: HttpGetBackend, post_fn: HttpPostBackend) -> None:
    """Route :func:`get` and :func:`post` through *get_fn* / *post_fn*.

    ``get_fn`` is awaited as ``get_fn(path, params)`` and ``post_fn`` as
    ``post_fn(path, json, params)``; both return parsed JSON.

    A backend owns the entire transport, so everything this module would
    otherwise supply is bypassed: the configured base URL, the API-key headers,
    the retry loop, the shared ``httpx`` client, and the POST authentication
    guard — the embedding application is expected to supply its own credentials.

    Raise :class:`KubecostClientError` from a backend to reuse the structured
    error mapping that :meth:`KubecostClientError.to_tool_error` and
    ``tools._common._handle_call_failure`` already implement. ``httpx``
    exceptions also map correctly if allowed to propagate.
    """
    global _backend_get, _backend_post
    _backend_get = get_fn
    _backend_post = post_fn


def reset_http_backend() -> None:
    """Restore the built-in ``httpx`` transport. Safe when no backend is installed."""
    global _backend_get, _backend_post
    _backend_get = None
    _backend_post = None


async def get(path: str, params: dict[str, Any] | None = None) -> Any:
    """Make a GET request to the Kubecost API.

    Authentication is optional. If no credentials are configured, the request
    will be made without authentication headers.

    Args:
        path: API path relative to the base URL (e.g., "/reporting/cost/run").
        params: Optional query parameters.

    Returns:
        Parsed JSON response.

    Raises:
        KubecostClientError: If the API returns a non-2xx status.
        httpx.RequestError: If the request fails after retries (timeout, connect, etc.).
    """
    if _backend_get is not None:
        return await _backend_get(path, params)
    return await _request("GET", path, params=params)


async def post(path: str, json: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> Any:
    """Make a POST request to the Kubecost API.

    Unlike :func:`get`, this **requires** a key from either source: a POST
    mutates state, so it is never sent unauthenticated. No tool calls this
    today — the MCP surface is read-only — but the guard stands for whenever
    a write tool is added. The guard does not apply when a backend is installed
    via :func:`set_http_backend`, because that backend owns authentication.

    Args:
        path: API path relative to the base URL (e.g., "/rightsizing/aws/recommendations/ec2/snooze").
        json: Optional JSON body payload.
        params: Optional query parameters.

    Returns:
        Parsed JSON response.

    Raises:
        ValueError: If neither an X-API-KEY header nor KUBECOST_API_KEY supplies a key.
        KubecostClientError: If the API returns a non-2xx status.
        httpx.RequestError: If the request fails after retries (timeout, connect, etc.).
    """
    if _backend_post is not None:
        return await _backend_post(path, json, params)

    headers = _build_headers()

    if KUBECOST_API_KEY_HEADER not in headers:
        raise ValueError(
            "No authentication configured. Set the KUBECOST_API_KEY environment variable "
            f"or send an {KUBECOST_API_KEY_HEADER} header with the request."
        )

    return await _request("POST", path, params=params, json=json, headers=headers)
