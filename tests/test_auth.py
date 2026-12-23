"""Tests for X-API-KEY resolution: client header, env fallback, and the gate flag."""

from __future__ import annotations

import re
from functools import partial
from typing import Any
from unittest.mock import patch

import httpx2
import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from pytest_httpx import HTTPXMock

from mcp_kubecost.auth import (
    MissingClientApiKeyError,
    client_supplied_api_key,
    resolve_api_key,
)
from mcp_kubecost.client import get
from mcp_kubecost.config.settings import AuthMode, Settings, is_http_mode

_SETTINGS: dict[str, Any] = dict(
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


def _settings(**overrides: Any) -> Settings:
    return Settings(**{**_SETTINGS, **overrides})


def _resolve(headers: dict[str, str], *, http_mode: bool = True, **overrides: Any) -> str | None:
    with (
        patch("mcp_kubecost.auth.get_http_headers", return_value=headers),
        patch("mcp_kubecost.auth.get_settings", return_value=_settings(**overrides)),
        patch("mcp_kubecost.auth.is_http_mode", return_value=http_mode),
    ):
        return resolve_api_key()


class TestClientSuppliedApiKey:
    def test_reads_lowercased_header(self):
        with patch("mcp_kubecost.auth.get_http_headers", return_value={"x-api-key": "abc"}):
            assert client_supplied_api_key() == "abc"

    def test_absent_header_is_none(self):
        with patch("mcp_kubecost.auth.get_http_headers", return_value={"user-agent": "x"}):
            assert client_supplied_api_key() is None

    def test_stdio_empty_headers_is_none(self):
        """get_http_headers() returns {} with no active HTTP request."""
        with patch("mcp_kubecost.auth.get_http_headers", return_value={}):
            assert client_supplied_api_key() is None

    def test_whitespace_only_header_is_none(self):
        with patch("mcp_kubecost.auth.get_http_headers", return_value={"x-api-key": "  "}):
            assert client_supplied_api_key() is None


class TestResolveApiKey:
    def test_header_wins_over_env(self):
        assert _resolve({"x-api-key": "caller"}, KUBECOST_API_KEY="env") == "caller"

    def test_env_used_when_no_header(self):
        assert _resolve({}, KUBECOST_API_KEY="env") == "env"

    def test_none_when_neither_configured(self):
        assert _resolve({}) is None

    def test_header_used_when_env_unset(self):
        assert _resolve({"x-api-key": "caller"}) == "caller"


class TestRequireClientApiKey:
    def test_http_without_header_raises(self):
        with pytest.raises(MissingClientApiKeyError):
            _resolve({}, require_client_api_key=True, KUBECOST_API_KEY="env")

    def test_http_with_header_passes(self):
        assert _resolve({"x-api-key": "caller"}, require_client_api_key=True) == "caller"

    def test_gate_rejects_before_env_fallback(self):
        """A configured env key must not satisfy a flag that demands a caller key."""
        with pytest.raises(MissingClientApiKeyError):
            _resolve({}, require_client_api_key=True, KUBECOST_API_KEY="env")

    def test_stdio_is_never_gated(self):
        """STDIO callers cannot send headers, so the flag must not apply there."""
        assert _resolve({}, http_mode=False, require_client_api_key=True, KUBECOST_API_KEY="env") == "env"

    def test_disabled_by_default_no_raise(self):
        assert _resolve({}) is None


def _server_calling_kubecost() -> FastMCP:
    server = FastMCP("t")

    @server.tool
    async def call_kubecost() -> dict:
        return await get("/model/allocation")

    return server


def _sent_key(httpx_mock: HTTPXMock) -> str:
    request = httpx_mock.get_request()
    assert request is not None
    return request.headers["X-API-KEY"]


class TestRequireClientApiKeyWithoutHttpHints:
    """A server started from Python leaves no trace of HTTP in argv or the environment."""

    @pytest.fixture(autouse=True)
    def gated_server_with_a_shared_key(self, monkeypatch):
        monkeypatch.delenv("FASTMCP_TRANSPORT", raising=False)
        monkeypatch.setattr("sys.argv", ["python", "my_server.py"])
        assert not is_http_mode()
        settings = _settings(require_client_api_key=True, KUBECOST_API_KEY="shared")
        with (
            patch("mcp_kubecost.auth.get_settings", return_value=settings),
            patch("mcp_kubecost.client.get_settings", return_value=settings),
        ):
            yield

    async def _call_over_http(self, headers: dict[str, str]):
        app = _server_calling_kubecost().http_app()
        in_process_client = partial(httpx2.AsyncClient, transport=httpx2.ASGITransport(app=app))
        transport = StreamableHttpTransport(
            "http://127.0.0.1/mcp", headers=headers, httpx_client_factory=in_process_client
        )
        async with app.router.lifespan_context(app), Client(transport) as client:
            return await client.call_tool("call_kubecost", raise_on_error=False)

    async def test_call_without_a_key_is_refused(self, httpx_mock: HTTPXMock):
        result = await self._call_over_http({})
        assert result.is_error
        assert "REQUIRE_CLIENT_API_KEY" in str(result.content)
        assert httpx_mock.get_requests() == []

    async def test_callers_key_is_sent(self, httpx_mock: HTTPXMock):
        httpx_mock.add_response(url=re.compile(r".*/model/allocation"), json={})
        await self._call_over_http({"X-API-KEY": "caller"})
        assert _sent_key(httpx_mock) == "caller"

    def test_background_task_from_a_call_without_a_key_is_refused(self):
        """A task worker has no live request, only the headers of the one that started it."""
        from fastmcp.server.dependencies import _background_task_headers  # private: no public way to set it

        token = _background_task_headers.set({"host": "mcp.example", "accept": "application/json"})
        try:
            with pytest.raises(MissingClientApiKeyError):
                resolve_api_key()
        finally:
            _background_task_headers.reset(token)

    async def test_without_an_http_request_the_environment_key_is_used(self, httpx_mock: HTTPXMock):
        """The in-memory transport has no HTTP request, like STDIO."""
        httpx_mock.add_response(url=re.compile(r".*/model/allocation"), json={})
        async with Client(_server_calling_kubecost()) as client:
            await client.call_tool("call_kubecost")
        assert _sent_key(httpx_mock) == "shared"
