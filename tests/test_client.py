"""Tests for client.py error mapping and outbound query-parameter fidelity."""

from __future__ import annotations

import re
import threading
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import truststore
from pytest_httpx import HTTPXMock

from mcp_kubecost.client import (
    KubecostClientError,
    _resolve_verify,
    get,
    kubecost_client_lifespan,
    post,
)
from mcp_kubecost.config.settings import AuthMode, Settings
from mcp_kubecost.errors import ErrorCode


class TestKubecostClientErrorToToolError:
    def _make(self, status_code: int) -> KubecostClientError:
        return KubecostClientError(
            status_code=status_code, message="err", url="http://x/model/savings", path="/model/savings"
        )

    def test_401_authentication_failed(self):
        te = self._make(401).to_tool_error()
        assert te.code == ErrorCode.AUTHENTICATION_FAILED
        assert te.retryable is False

    def test_403_permission_denied(self):
        te = self._make(403).to_tool_error()
        assert te.code == ErrorCode.PERMISSION_DENIED
        assert te.retryable is False
        assert "http://x" not in te.message
        assert "/model/savings" in te.message

    def test_404_not_found(self):
        te = self._make(404).to_tool_error()
        assert te.code == ErrorCode.NOT_FOUND
        assert te.retryable is False
        assert "http://x" not in te.message
        assert "/model/savings" in te.message

    def test_429_rate_limited(self):
        te = self._make(429).to_tool_error()
        assert te.code == ErrorCode.RATE_LIMITED
        assert te.retryable is True
        assert te.context["retry_after_seconds"] == 30

    def test_500_server_error(self):
        te = self._make(500).to_tool_error()
        assert te.code == ErrorCode.UPSTREAM_TIMEOUT
        assert te.retryable is True

    def test_503_server_error(self):
        te = self._make(503).to_tool_error()
        assert te.code == ErrorCode.UPSTREAM_TIMEOUT

    def test_400_bad_request(self):
        te = self._make(400).to_tool_error()
        assert te.code == ErrorCode.DATA_UNAVAILABLE
        assert te.retryable is False
        assert "err" in te.message
        assert te.context["raw_message"] == "err"

    def test_402_includes_kubecost_payload(self):
        body = "Enterprise feature: requested window of 16d is greater than maximum of 360h0m0s"
        exc = KubecostClientError(
            status_code=402,
            message=body,
            url="http://x/model/allocation",
            path="/model/allocation",
        )
        te = exc.to_tool_error()
        assert te.code == ErrorCode.INVALID_INPUT
        assert te.retryable is False
        assert body in te.message
        assert "Enterprise license" in te.message
        assert te.context["raw_message"] == body
        assert "shorter window" in te.suggested_action

    def test_html_error_page_is_not_included(self):
        exc = KubecostClientError(
            status_code=400,
            message="<!DOCTYPE html><html><body>nginx error</body></html>",
            url="http://x/model/allocation",
            path="/model/allocation",
        )
        te = exc.to_tool_error()
        assert "nginx error" not in te.message
        assert te.context["raw_message"] == ""

    def test_str_contains_status_and_url(self):
        exc = self._make(404)
        assert "404" in str(exc)
        assert "http://x" in str(exc)


# ---------------------------------------------------------------------------
# Outbound query parameters
# ---------------------------------------------------------------------------

_BASE_SETTINGS: dict[str, Any] = dict(
    kubecost_base_url="http://localhost:9090",
    kubecost_api_base_path="/model",
    KUBECOST_API_KEY=None,
    require_client_api_key=False,
    ssl_verify=True,
    request_timeout_seconds=300.0,
    retry_count=2,
    default_window="15d",
    enable_view_id_support=False,
    log_level="INFO",
    rate_limit_requests_per_second=10.0,
    rate_limit_burst_capacity=20,
    max_concurrent_tool_calls=10,
    auth_mode=AuthMode.NONE,
    oidc_issuer_url=None,
    oidc_client_id=None,
    oidc_client_secret=None,
    oidc_audience=None,
    external_url=None,
    oidc_required_scopes=["openid", "profile"],
    oidc_allowed_client_redirect_uris=None,
    oidc_storage_path="/tmp/mcp-kubecost-test-oauth",
    oidc_jwt_signing_key=None,
    oidc_storage_encryption_key=None,
    oidc_ephemeral_keys=False,
)


def _settings() -> Settings:
    return Settings(**_BASE_SETTINGS)


@pytest.mark.asyncio
async def test_get_sends_caller_params_verbatim(httpx_mock: HTTPXMock):
    """The client is a pass-through: it adds no query parameters of its own.

    ``viewId`` used to be injected here under the ``USE_CAC_VIEWS`` setting. It is
    now an explicit ``view_id`` tool parameter threaded through the fetch helpers,
    so the transport must not second-guess what a tool asked for.
    """
    httpx_mock.add_response(
        method="GET",
        url=re.compile(r"http://localhost:9090/model/allocation"),
        json={"data": []},
    )
    with patch("mcp_kubecost.client.get_settings", return_value=_settings()):
        await get("/model/allocation", params={"window": "7d", "viewId": "0"})

    request = httpx_mock.get_request()
    assert request is not None
    assert request.url.params["window"] == "7d"
    assert request.url.params["viewId"] == "0"


@pytest.mark.asyncio
async def test_get_injects_no_view_id_of_its_own(httpx_mock: HTTPXMock):
    httpx_mock.add_response(
        method="GET",
        url=re.compile(r"http://localhost:9090/model/allocation"),
        json={"data": []},
    )
    with patch("mcp_kubecost.client.get_settings", return_value=_settings()):
        await get("/model/allocation", params={"window": "7d"})

    request = httpx_mock.get_request()
    assert request is not None
    assert "viewId" not in request.url.params


# ---------------------------------------------------------------------------
# Integration: the API key travels as an X-API-KEY header
# ---------------------------------------------------------------------------


def _auth_settings(**overrides: Any) -> Settings:
    """Settings for the auth path; overrides apply on top of the base dict."""
    merged: dict[str, Any] = {**_BASE_SETTINGS, **overrides}
    return Settings(**merged)


async def _get_with(headers: dict[str, str], settings: Settings) -> Any:
    """Run a GET with a stubbed inbound header set and stubbed settings."""
    with (
        patch("mcp_kubecost.auth.get_http_headers", return_value=headers),
        patch("mcp_kubecost.auth.get_settings", return_value=settings),
        patch("mcp_kubecost.client.get_settings", return_value=settings),
    ):
        return await get("/model/allocation")


def _stub_allocation(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        method="GET",
        url=re.compile(r"http://localhost:9090/model/allocation"),
        json={"data": []},
    )


def _sent_headers(httpx_mock: HTTPXMock) -> httpx.Headers:
    """Headers of the request that actually went out."""
    request = httpx_mock.get_request()
    assert request is not None
    return request.headers


@pytest.mark.asyncio
async def test_env_api_key_is_sent_as_x_api_key_header(httpx_mock: HTTPXMock):
    """KUBECOST_API_KEY goes out as X-API-KEY, never as Basic auth."""
    _stub_allocation(httpx_mock)
    await _get_with({}, _auth_settings(KUBECOST_API_KEY="env-key"))

    headers = _sent_headers(httpx_mock)
    assert headers["X-API-KEY"] == "env-key"
    assert "authorization" not in headers


@pytest.mark.asyncio
async def test_client_header_overrides_env_api_key(httpx_mock: HTTPXMock):
    _stub_allocation(httpx_mock)
    await _get_with({"x-api-key": "caller-key"}, _auth_settings(KUBECOST_API_KEY="env-key"))

    assert _sent_headers(httpx_mock)["X-API-KEY"] == "caller-key"


@pytest.mark.asyncio
async def test_client_header_used_when_no_env_key(httpx_mock: HTTPXMock):
    _stub_allocation(httpx_mock)
    await _get_with({"x-api-key": "caller-key"}, _auth_settings())

    assert _sent_headers(httpx_mock)["X-API-KEY"] == "caller-key"


@pytest.mark.asyncio
async def test_no_key_anywhere_sends_no_auth_header(httpx_mock: HTTPXMock):
    """The unconfigured default: an unauthenticated request, as before."""
    _stub_allocation(httpx_mock)
    await _get_with({}, _auth_settings())

    headers = _sent_headers(httpx_mock)
    assert "x-api-key" not in headers
    assert "authorization" not in headers


@pytest.mark.asyncio
async def test_blank_client_header_falls_back_to_env_key(httpx_mock: HTTPXMock):
    _stub_allocation(httpx_mock)
    await _get_with({"x-api-key": "   "}, _auth_settings(KUBECOST_API_KEY="env-key"))

    assert _sent_headers(httpx_mock)["X-API-KEY"] == "env-key"


# ---------------------------------------------------------------------------
# post() requires a key from either source
# ---------------------------------------------------------------------------


async def _post_with(headers: dict[str, str], settings: Settings) -> Any:
    with (
        patch("mcp_kubecost.auth.get_http_headers", return_value=headers),
        patch("mcp_kubecost.auth.get_settings", return_value=settings),
        patch("mcp_kubecost.client.get_settings", return_value=settings),
    ):
        return await post("/model/snooze", json={"id": 1})


@pytest.mark.asyncio
async def test_post_accepts_client_supplied_key(httpx_mock: HTTPXMock):
    """A caller-supplied key satisfies post()'s auth requirement."""
    httpx_mock.add_response(method="POST", url=re.compile(r"http://localhost:9090/model/snooze"), json={"ok": True})
    await _post_with({"x-api-key": "caller-key"}, _auth_settings())

    assert _sent_headers(httpx_mock)["X-API-KEY"] == "caller-key"


@pytest.mark.asyncio
async def test_post_raises_when_no_key_available():
    """_common.py matches on this message prefix, so it must not drift."""
    with pytest.raises(ValueError, match="^No authentication configured"):
        await _post_with({}, _auth_settings())


# ---------------------------------------------------------------------------
# Timeout and retries from settings
# ---------------------------------------------------------------------------


def _allocation_url() -> re.Pattern[str]:
    return re.compile(r"http://localhost:9090/model/allocation")


@pytest.mark.asyncio
async def test_get_uses_configured_timeout(httpx_mock: HTTPXMock):
    _stub_allocation(httpx_mock)
    captured: dict[str, Any] = {}
    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        captured.update(kwargs)
        return real_client(*args, **kwargs)

    with patch("mcp_kubecost.client.httpx.AsyncClient", side_effect=factory):
        await _get_with({}, _auth_settings(request_timeout_seconds=7.5))

    timeout = captured["timeout"]
    assert timeout.read == 7.5
    assert timeout.connect == 10.0
    assert timeout.write == 10.0
    assert timeout.pool == 10.0


@pytest.mark.asyncio
async def test_get_retries_connect_error_then_succeeds(httpx_mock: HTTPXMock):
    httpx_mock.add_exception(httpx.ConnectError("boom"))
    httpx_mock.add_response(method="GET", url=_allocation_url(), json={"data": []})

    with patch("mcp_kubecost.client.asyncio.sleep", new_callable=AsyncMock) as sleep:
        result = await _get_with({}, _auth_settings(retry_count=2))

    assert result == {"data": []}
    assert len(httpx_mock.get_requests()) == 2
    sleep.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_retries_503_then_succeeds(httpx_mock: HTTPXMock):
    httpx_mock.add_response(method="GET", url=_allocation_url(), status_code=503, text="unavailable")
    httpx_mock.add_response(method="GET", url=_allocation_url(), json={"data": []})

    with patch("mcp_kubecost.client.asyncio.sleep", new_callable=AsyncMock):
        result = await _get_with({}, _auth_settings(retry_count=2))

    assert result == {"data": []}
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.asyncio
async def test_get_does_not_retry_client_errors(httpx_mock: HTTPXMock):
    httpx_mock.add_response(method="GET", url=_allocation_url(), status_code=400, text="bad request")

    with pytest.raises(KubecostClientError) as exc_info:
        await _get_with({}, _auth_settings(retry_count=2))

    assert exc_info.value.status_code == 400
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_get_exhausts_retries_on_503(httpx_mock: HTTPXMock):
    for _ in range(3):
        httpx_mock.add_response(method="GET", url=_allocation_url(), status_code=503, text="unavailable")

    with (
        patch("mcp_kubecost.client.asyncio.sleep", new_callable=AsyncMock),
        pytest.raises(KubecostClientError) as exc_info,
    ):
        await _get_with({}, _auth_settings(retry_count=2))

    assert exc_info.value.status_code == 503
    assert len(httpx_mock.get_requests()) == 3


@pytest.mark.asyncio
async def test_get_retry_count_zero_does_not_retry(httpx_mock: HTTPXMock):
    httpx_mock.add_exception(httpx.ConnectError("boom"))

    with pytest.raises(httpx.ConnectError):
        await _get_with({}, _auth_settings(retry_count=0))

    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_get_reuses_one_client_across_retries(httpx_mock: HTTPXMock):
    httpx_mock.add_response(method="GET", url=_allocation_url(), status_code=503)
    httpx_mock.add_response(method="GET", url=_allocation_url(), json={"data": []})
    real_client = httpx.AsyncClient
    clients_created = 0

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        nonlocal clients_created
        clients_created += 1
        return real_client(*args, **kwargs)

    with (
        patch("mcp_kubecost.client.httpx.AsyncClient", side_effect=factory),
        patch("mcp_kubecost.client.asyncio.sleep", new_callable=AsyncMock),
    ):
        await _get_with({}, _auth_settings(retry_count=2))

    assert clients_created == 1


@pytest.mark.asyncio
async def test_lifespan_reuses_client_across_calls_and_closes_it(httpx_mock: HTTPXMock):
    httpx_mock.add_response(method="GET", url=_allocation_url(), json={"call": 1})
    httpx_mock.add_response(method="GET", url=_allocation_url(), json={"call": 2})
    real_client = httpx.AsyncClient
    created: list[httpx.AsyncClient] = []

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        client = real_client(*args, **kwargs)
        created.append(client)
        return client

    settings = _auth_settings()
    with (
        patch("mcp_kubecost.client.httpx.AsyncClient", side_effect=factory),
        patch("mcp_kubecost.client.get_settings", return_value=settings),
        patch("mcp_kubecost.auth.get_settings", return_value=settings),
        patch("mcp_kubecost.auth.get_http_headers", return_value={}),
    ):
        async with kubecost_client_lifespan(None):
            assert await get("/model/allocation") == {"call": 1}
            assert await get("/model/allocation") == {"call": 2}
            assert len(created) == 1
            assert created[0].is_closed is False

    assert created[0].is_closed is True


@pytest.mark.asyncio
async def test_post_does_not_retry_transient_status(httpx_mock: HTTPXMock):
    httpx_mock.add_response(method="POST", url=re.compile(r"http://localhost:9090/model/snooze"), status_code=503)

    with pytest.raises(KubecostClientError) as exc_info:
        await _post_with({}, _auth_settings(KUBECOST_API_KEY="env-key", retry_count=2))

    assert exc_info.value.status_code == 503
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_post_does_not_retry_transport_error(httpx_mock: HTTPXMock):
    httpx_mock.add_exception(httpx.ConnectError("boom"))

    with pytest.raises(httpx.ConnectError):
        await _post_with({}, _auth_settings(KUBECOST_API_KEY="env-key", retry_count=2))

    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_get_uses_full_jitter_backoff(httpx_mock: HTTPXMock):
    httpx_mock.add_response(method="GET", url=_allocation_url(), status_code=503)
    httpx_mock.add_response(method="GET", url=_allocation_url(), json={"data": []})

    with (
        patch("mcp_kubecost.client.random.uniform", return_value=0.125) as uniform,
        patch("mcp_kubecost.client.asyncio.sleep", new_callable=AsyncMock) as sleep,
    ):
        await _get_with({}, _auth_settings(retry_count=1))

    uniform.assert_called_once_with(0.0, 0.25)
    sleep.assert_awaited_once_with(0.125)


@pytest.mark.asyncio
async def test_get_honors_numeric_retry_after_with_cap(httpx_mock: HTTPXMock):
    httpx_mock.add_response(method="GET", url=_allocation_url(), status_code=429, headers={"Retry-After": "90"})
    httpx_mock.add_response(method="GET", url=_allocation_url(), json={"data": []})

    with patch("mcp_kubecost.client.asyncio.sleep", new_callable=AsyncMock) as sleep:
        await _get_with({}, _auth_settings(retry_count=1))

    sleep.assert_awaited_once_with(30.0)


@pytest.mark.asyncio
async def test_get_honors_http_date_retry_after(httpx_mock: HTTPXMock):
    retry_at = format_datetime(datetime.now(UTC) + timedelta(seconds=10), usegmt=True)
    httpx_mock.add_response(method="GET", url=_allocation_url(), status_code=503, headers={"Retry-After": retry_at})
    httpx_mock.add_response(method="GET", url=_allocation_url(), json={"data": []})

    with patch("mcp_kubecost.client.asyncio.sleep", new_callable=AsyncMock) as sleep:
        await _get_with({}, _auth_settings(retry_count=1))

    sleep.assert_awaited_once()
    delay = sleep.await_args_list[0].args[0]
    assert 8.0 <= delay <= 10.0


class _CookieSettingKubecost(BaseHTTPRequestHandler):
    """Answers every GET with a session cookie for the caller's key, and records requests."""

    received: list[tuple[str | None, str | None]] = []  # (X-API-KEY, Cookie)

    def do_GET(self):
        key = self.headers.get("X-API-KEY")
        self.received.append((key, self.headers.get("Cookie")))
        self.send_response(200)
        self.send_header("Set-Cookie", f"session={key}; Path=/")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, format, *args):
        pass


@pytest.fixture
def cookie_setting_kubecost():
    """A real server on a free port, so httpx's own cookie handling runs."""
    _CookieSettingKubecost.received = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CookieSettingKubecost)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.asyncio
async def test_no_cookie_is_shared_between_callers(cookie_setting_kubecost):
    settings = _auth_settings(kubecost_base_url=cookie_setting_kubecost)
    for key in ("alice", "bob", "alice"):
        await _get_with({"x-api-key": key}, settings)

    assert _CookieSettingKubecost.received == [("alice", None), ("bob", None), ("alice", None)]


class TestResolveVerify:
    """``verify=True`` must mean the OS trust store, not httpx's bundled certifi PEM.

    That is what FastMCP's ``httpx2`` client uses for OIDC discovery, so anchoring
    both paths on the same certificates is what lets one private CA — mounted via
    the chart's ``global.updateCaTrust`` — cover Kubecost and the identity provider.
    """

    def test_true_resolves_to_the_os_trust_store(self):
        context = _resolve_verify(True)
        assert isinstance(context, truststore.SSLContext)

    def test_false_disables_verification(self):
        assert _resolve_verify(False) is False

    def test_bundle_path_passes_through(self):
        assert _resolve_verify("/etc/mcp-kubecost/ca/ca.crt") == "/etc/mcp-kubecost/ca/ca.crt"
