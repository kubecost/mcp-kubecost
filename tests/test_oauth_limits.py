"""Tests for the size and rate limits on the unauthenticated OAuth routes."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Mapping
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch
from urllib.parse import urlencode

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from mcp_kubecost.config.oidc import MCP_PATH
from mcp_kubecost.oauth_limits import (
    _AUTHORIZE_PATH,
    _CONSENT_PATH,
    _LIMITED_METHODS,
    _OAUTH_GLOBAL_BURST,
    _OAUTH_MAX_BODY_BYTES,
    _OAUTH_MAX_QUERY_BYTES,
    _REGISTER_PATH,
    OAuthLimitMiddleware,
    _new_limiters,
    _RateLimiter,
)
from mcp_kubecost.server import KubecostMCP
from tests.test_oidc import _OIDC, _real_proxy, _settings


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _limiter(**kwargs) -> tuple[_RateLimiter, _Clock]:
    clock = _Clock()
    defaults = dict(global_per_minute=60, global_burst=3)
    return _RateLimiter(**{**defaults, **kwargs}, clock=clock), clock


class TestRateLimiter:
    def test_burst_and_refill(self):
        limiter, clock = _limiter()
        assert [limiter.allow() for _ in range(4)] == [True, True, True, False]
        clock.now += 0.5
        assert limiter.allow() is False
        clock.now += 0.5
        assert limiter.allow() is True
        assert limiter.allow() is False
        clock.now += 3600
        assert [limiter.allow() for _ in range(4)] == [True, True, True, False]


def _app(limiters: Mapping[str, _RateLimiter]) -> Starlette:
    """Stand-in OAuth routes; a path missing from ``limiters`` gets the production budget."""

    async def ok(_request):
        return JSONResponse({"ok": True}, status_code=201)

    return Starlette(
        routes=[
            *(Route(path, ok, methods=["GET", "POST", "OPTIONS"]) for path in _LIMITED_METHODS),
            Route("/mcp", ok, methods=["POST"]),
        ],
        middleware=[Middleware(OAuthLimitMiddleware, limiters=_new_limiters() | dict(limiters))],
    )


def _client(app: Starlette) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://mcp.example")


def _proxied_app(limiter: _RateLimiter, trusted_hosts: str) -> Any:
    # Uvicorn uses narrower ASGI event types than Starlette/httpx for the same protocol.
    return ProxyHeadersMiddleware(cast(Any, _app({_REGISTER_PATH: limiter})), trusted_hosts=trusted_hosts)


@pytest.fixture
def client():
    limiter, _ = _limiter(global_burst=2)
    transport = httpx.ASGITransport(app=_app({_REGISTER_PATH: limiter}), client=("9.9.9.9", 12345))
    return httpx.AsyncClient(transport=transport, base_url="https://mcp.example")


class TestOAuthLimitMiddleware:
    @pytest.mark.parametrize(
        ("trusted_hosts", "peer", "expected"),
        [
            ("", "10.0.0.1", [201, 201, 429]),
            ("10.0.0.0/24", "192.0.2.1", [201, 201, 429]),
            ("10.0.0.0/24", "10.0.0.1", [201, 201, 429]),
        ],
    )
    async def test_forwarded_ips_cannot_split_global_budget(self, trusted_hosts, peer, expected):
        limiter, _ = _limiter(global_burst=2)
        app = _proxied_app(limiter, trusted_hosts)
        transport = httpx.ASGITransport(app=app, client=(peer, 12345))
        async with httpx.AsyncClient(transport=transport, base_url="https://mcp.example") as client:
            statuses = [
                (await client.post(_REGISTER_PATH, headers={"X-Forwarded-For": f"198.51.100.{i}"})).status_code
                for i in range(3)
            ]
        assert statuses == expected

    async def test_trusted_proxy_appending_real_ip_does_not_trust_spoofed_prefix(self):
        limiter, _ = _limiter(global_burst=2)
        app = _proxied_app(limiter, "10.0.0.0/24")
        transport = httpx.ASGITransport(app=app, client=("10.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="https://mcp.example") as client:
            statuses = [
                (
                    await client.post(_REGISTER_PATH, headers={"X-Forwarded-For": f"198.51.100.{i}, 203.0.113.42"})
                ).status_code
                for i in range(3)
            ]
        assert statuses == [201, 201, 429]

    async def test_register_post_is_limited(self, client):
        async with client:
            statuses = [(await client.post(_REGISTER_PATH, json={})).status_code for _ in range(3)]
            response = await client.post(_REGISTER_PATH, json={})
        assert statuses == [201, 201, 429]
        assert response.status_code == 429
        assert response.headers["retry-after"] == "60"
        assert response.headers["content-type"] == "application/json"
        assert json.loads(response.content)["error"] == "rate_limited"

    async def test_other_paths_and_methods_are_untouched(self, client):
        async with client:
            for _ in range(5):
                assert (await client.post("/mcp", json={})).status_code == 201
                assert (await client.get(_REGISTER_PATH)).status_code == 201
            # The register POST budget is still intact.
            assert (await client.post(_REGISTER_PATH, json={})).status_code == 201

    @pytest.mark.parametrize(
        ("path", "method"),
        [
            (_AUTHORIZE_PATH, "GET"),
            (_AUTHORIZE_PATH, "HEAD"),
            (_AUTHORIZE_PATH, "POST"),
            (_CONSENT_PATH, "GET"),
            (_CONSENT_PATH, "HEAD"),
        ],
    )
    async def test_each_writing_route_is_limited_on_its_own_budget(self, path, method):
        app = _app({_REGISTER_PATH: _limiter(global_burst=1)[0], path: _limiter(global_burst=1)[0]})
        async with _client(app) as client:
            flood = [(await client.request(method, path)).status_code for _ in range(2)]
            registration = await client.post(_REGISTER_PATH)
        assert flood == [201, 429]
        assert registration.status_code == 201

    async def test_a_registration_flood_does_not_block_sign_in(self):
        async with _client(_app({_REGISTER_PATH: _limiter(global_burst=1)[0]})) as client:
            flood = [(await client.post(_REGISTER_PATH)).status_code for _ in range(2)]
            authorization = await client.get(_AUTHORIZE_PATH)
            consent = await client.get(_CONSENT_PATH)
        assert flood == [201, 429]
        assert (authorization.status_code, consent.status_code) == (201, 201)

    async def test_requests_that_write_nothing_are_not_counted(self):
        limiter = _limiter(global_burst=1)[0]
        async with _client(_app({_AUTHORIZE_PATH: limiter, _CONSENT_PATH: limiter})) as client:
            for _ in range(3):
                assert (await client.options(_AUTHORIZE_PATH)).status_code == 201
                assert (await client.post(_CONSENT_PATH)).status_code == 201
        assert limiter.allow() is True


async def test_the_oidc_app_limits_each_route_separately(tmp_path: Path):
    mcp = KubecostMCP("t", auth=_real_proxy(tmp_path))
    frozen = _new_limiters(clock=lambda: 0.0)
    with (
        patch("mcp_kubecost.server.get_settings", return_value=_settings(**_OIDC)),
        patch("mcp_kubecost.oauth_limits._oauth_limiters", frozen),
    ):
        async with _client(mcp.http_app(host_origin_protection=False)) as client:
            flood = [(await client.get(_AUTHORIZE_PATH)).status_code for _ in range(_OAUTH_GLOBAL_BURST + 1)]
            consent = await client.get(_CONSENT_PATH)
            registration = await client.post(_REGISTER_PATH, json={})
    assert flood[-1] == 429
    assert 429 not in (*flood[:-1], consent.status_code, registration.status_code)


_AUTHORIZATION = {
    "client_id": "client",  # the upstream client id, which needs no registration
    "redirect_uri": "http://127.0.0.1:41234/callback",
    "response_type": "code",
    "code_challenge": "c" * 43,
    "code_challenge_method": "S256",
}


def _registration_body(size: int) -> tuple[str, str, bytes]:
    body = {"redirect_uris": [_AUTHORIZATION["redirect_uri"]], "client_name": ""}
    body["client_name"] = "n" * (size - len(json.dumps(body)))
    return _REGISTER_PATH, "application/json", json.dumps(body).encode()


def _authorization_form(size: int) -> tuple[str, str, bytes]:
    padding = size - len(urlencode({**_AUTHORIZATION, "state": ""}))
    form = urlencode({**_AUTHORIZATION, "state": "s" * padding})
    return _AUTHORIZE_PATH, "application/x-www-form-urlencoded", form.encode()


def _authorization_url(query_size: int) -> str:
    padding = query_size - len(urlencode({**_AUTHORIZATION, "state": ""}))
    return f"{_AUTHORIZE_PATH}?{urlencode({**_AUTHORIZATION, 'state': 's' * padding})}"


async def _chunks(body: bytes) -> AsyncGenerator[bytes]:
    for start in range(0, len(body), 1024):
        yield body[start : start + 1024]


def _stored_files(storage_dir: Path) -> int:
    return len(list(storage_dir.glob("*/*.json")))


def _provider_client(storage_dir: Path) -> httpx.AsyncClient:
    """The real OAuth routes, with a budget of one request per route."""
    limiters = {path: _limiter(global_burst=1)[0] for path in _LIMITED_METHODS}
    routes = _real_proxy(storage_dir).get_routes(MCP_PATH)
    return _client(Starlette(routes=routes, middleware=[Middleware(OAuthLimitMiddleware, limiters=limiters)]))


class TestRequestSizeCaps:
    @pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
    @pytest.mark.parametrize("request_of", [_registration_body, _authorization_form])
    async def test_body_cap(self, tmp_path: Path, request_of, chunked: bool):
        async def post(client: httpx.AsyncClient, size: int) -> httpx.Response:
            path, content_type, body = request_of(size)
            assert len(body) == size
            response = await client.post(
                path, content=_chunks(body) if chunked else body, headers={"content-type": content_type}
            )
            assert ("content-length" in response.request.headers) is not chunked
            return response

        async with _provider_client(tmp_path) as client:
            refused = await post(client, _OAUTH_MAX_BODY_BYTES + 1)
            assert refused.status_code == 413
            assert _stored_files(tmp_path) == 0
            # The budget of one is still there for a request of the largest allowed size.
            accepted = await post(client, _OAUTH_MAX_BODY_BYTES)
        assert accepted.status_code in (201, 302)
        assert _stored_files(tmp_path) == 1

    @pytest.mark.parametrize("method", ["GET", "HEAD"])
    async def test_query_cap(self, tmp_path: Path, method: str):
        async with _provider_client(tmp_path) as client:
            refused = await client.request(method, _authorization_url(_OAUTH_MAX_QUERY_BYTES + 1))
            assert refused.status_code == 414
            assert refused.headers["content-type"] == "application/json"
            assert method == "HEAD" or refused.json()["error"] == "uri_too_long"
            assert _stored_files(tmp_path) == 0
            accepted = await client.get(_authorization_url(_OAUTH_MAX_QUERY_BYTES))
        assert accepted.status_code == 302
        assert len(accepted.request.url.query) == _OAUTH_MAX_QUERY_BYTES
        assert _stored_files(tmp_path) == 1


def test_limited_paths_are_the_ones_the_provider_mounts(tmp_path):
    mounted = {route.path for route in _real_proxy(tmp_path).get_routes(MCP_PATH)}
    assert set(_LIMITED_METHODS) <= mounted
