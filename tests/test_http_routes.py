"""Tests for unauthenticated HTTP custom routes used by Kubernetes probes."""

from __future__ import annotations

import dataclasses
import json
import logging
from typing import Literal
from unittest.mock import MagicMock

import fastmcp
import httpx
import pytest
from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.server.middleware.rate_limiting import RateLimitingMiddleware
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from mcp_kubecost.branding import FAVICON_PNG
from mcp_kubecost.config.settings import AuthMode, get_settings
from mcp_kubecost.logging_fastmcp import HealthProbeLogFilter
from mcp_kubecost.middleware import ToolConcurrencyLimitMiddleware
from mcp_kubecost.server import KubecostMCP, favicon_endpoint, health_endpoint, mcp, version_endpoint


def _custom_route_paths() -> set[str]:
    return {route.path for route in mcp._get_additional_http_routes() if isinstance(route, Route)}


def _json_body(response: Response) -> dict:
    return json.loads(bytes(response.body))


def _access_record(path: str) -> logging.LogRecord:
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("10.0.0.1:1", "GET", path, "1.1", 200),
        exc_info=None,
    )


class TestHealthRoute:
    def test_registered(self):
        assert "/health" in _custom_route_paths()

    async def test_returns_ok(self):
        response = await health_endpoint(MagicMock(spec=Request))
        assert response.status_code == 200
        assert _json_body(response) == {"status": "ok"}

    def test_access_log_filter_is_installed(self):
        access = logging.getLogger("uvicorn.access")
        assert any(isinstance(f, HealthProbeLogFilter) for f in access.filters)

    def test_access_log_filter_drops_health(self):
        filt = HealthProbeLogFilter()
        assert filt.filter(_access_record("/health")) is False
        assert filt.filter(_access_record("/health?ready=1")) is False

    def test_access_log_filter_keeps_other_paths(self):
        filt = HealthProbeLogFilter()
        assert filt.filter(_access_record("/mcp")) is True
        assert filt.filter(_access_record("/version")) is True


class TestVersionRoute:
    def test_registered(self):
        assert "/version" in _custom_route_paths()

    async def test_returns_package_version(self):
        response = await version_endpoint(MagicMock(spec=Request))
        assert response.status_code == 200
        payload = _json_body(response)
        assert "version" in payload
        assert payload["version"]


class TestFaviconRoute:
    """Browsers request /favicon.ico for any HTML page that declares no icon.

    The branded OAuth pages declare one inline so they never ask, but FastMCP also
    returns bare HTML fragments with no <head>, and a browser pointed at /mcp or a
    404 asks too. Serving it keeps those out of the access log as 404s.
    """

    def test_registered(self):
        assert "/favicon.ico" in _custom_route_paths()

    async def test_serves_the_kubecost_mark_as_png(self):
        response = await favicon_endpoint(MagicMock(spec=Request))
        assert response.status_code == 200
        assert response.media_type == "image/png"
        body = bytes(response.body)
        assert body[:4] == b"\x89PNG"
        assert body == FAVICON_PNG

    async def test_is_cacheable(self):
        response = await favicon_endpoint(MagicMock(spec=Request))
        assert "max-age" in response.headers["cache-control"]


class TestRuntimeProtection:
    def test_rate_and_concurrency_middleware_are_registered(self):
        rate = next(item for item in mcp.middleware if isinstance(item, RateLimitingMiddleware))
        concurrency = next(item for item in mcp.middleware if isinstance(item, ToolConcurrencyLimitMiddleware))

        assert rate.max_requests_per_second == 10.0
        assert rate.burst_capacity == 20
        assert rate.global_limit is True
        assert concurrency.max_concurrent == 10
        assert concurrency.timeout_seconds == 600.0


class TestProbesStayUnauthenticatedWithAuthEnabled:
    """Drive the real ASGI stack (auth middleware included) instead of calling
    handlers directly, so this actually exercises the "probes bypass OIDC" claim.
    """

    def _authed_app(self):
        app = FastMCP("probe-auth-test", auth=StaticTokenVerifier(tokens={"valid-token": {"client_id": "c"}}))

        @app.custom_route("/health", methods=["GET"])
        async def health(_request: Request) -> Response:
            return await health_endpoint(_request)

        @app.custom_route("/version", methods=["GET"])
        async def version(_request: Request) -> Response:
            return await version_endpoint(_request)

        @app.custom_route("/favicon.ico", methods=["GET"])
        async def favicon(_request: Request) -> Response:
            return await favicon_endpoint(_request)

        return app

    async def test_health_returns_200_without_credentials(self):
        transport = httpx.ASGITransport(app=self._authed_app().http_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    async def test_version_returns_200_without_credentials(self):
        transport = httpx.ASGITransport(app=self._authed_app().http_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/version")
        assert response.status_code == 200
        assert "version" in response.json()

    async def test_favicon_returns_200_without_credentials(self):
        """A browser hits this mid-OAuth, before any token exists."""
        transport = httpx.ASGITransport(app=self._authed_app().http_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/favicon.ico")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("image/png")

    async def test_mcp_endpoint_rejects_missing_credentials(self):
        transport = httpx.ASGITransport(app=self._authed_app().http_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/mcp", json={})
        assert response.status_code == 401


class TestBrowserCors:
    """A browser MCP client preflights /mcp before it may send Authorization.

    The Streamable HTTP transport answers only GET/POST/DELETE, so without the
    app-wide CORS middleware that preflight is a bare 405 and the client never
    sends the real request.
    """

    def _app(self):
        server = KubecostMCP("cors-test", auth=StaticTokenVerifier(tokens={"valid-token": {"client_id": "c"}}))
        return server.http_app()

    async def test_preflight_allows_the_headers_an_mcp_client_sends(self):
        transport = httpx.ASGITransport(app=self._app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.options(
                "/mcp",
                headers={
                    "Origin": "http://127.0.0.1:6274",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "authorization,content-type,mcp-session-id",
                },
            )

        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "*"
        allowed = {h.strip().lower() for h in response.headers["access-control-allow-headers"].split(",")}
        assert {"authorization", "mcp-session-id", "mcp-protocol-version"} <= allowed

    async def test_401_exposes_the_discovery_hint_to_the_browser(self):
        """`resource_metadata` on the 401 is where OAuth discovery starts; a
        cross-origin caller cannot read that header unless it is exposed."""
        transport = httpx.ASGITransport(app=self._app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/mcp", json={}, headers={"Origin": "http://127.0.0.1:6274"})

        assert response.status_code == 401
        assert response.headers["access-control-allow-origin"] == "*"
        exposed = {h.strip().lower() for h in response.headers["access-control-expose-headers"].split(",")}
        assert {"www-authenticate", "mcp-session-id"} <= exposed


_FOREIGN_ORIGIN = "http://evil.example"
_LOOPBACK_ORIGIN = "http://localhost:6274"


async def _allowed_origins(app, origin: str, base_url: str = "http://test") -> tuple[str | None, str | None]:
    """``access-control-allow-origin`` on a preflight and on an actual request."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
        preflight = await client.options("/mcp", headers={"Origin": origin, "Access-Control-Request-Method": "POST"})
        # /version needs no MCP session or lifespan, and passes through the same CORS layer.
        actual = await client.get("/version", headers={"Origin": origin})
    return preflight.headers.get("access-control-allow-origin"), actual.headers.get("access-control-allow-origin")


async def _unlisted_host_status(app) -> int:
    """Status for a Host on no allowlist; only an active strict guard answers 421."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return (await client.post("/mcp", json={}, headers={"Host": "unlisted.example"})).status_code


def _open_server() -> KubecostMCP:
    server = KubecostMCP("cors-open-test")
    server.custom_route("/version", methods=["GET"])(version_endpoint)
    return server


class TestBrowserCorsWithoutLogin:
    """Without a login or listed origins, only the strict guard may hand out ``*``."""

    @pytest.fixture(autouse=True)
    def _guard_setting_unset(self, monkeypatch):
        monkeypatch.setattr(fastmcp.settings, "http_host_origin_protection", None)
        monkeypatch.setattr(fastmcp.settings, "http_allowed_origins", None)

    async def test_foreign_origin_gets_nothing(self):
        assert await _allowed_origins(_open_server().http_app(), _FOREIGN_ORIGIN) == (None, None)

    @pytest.mark.parametrize(
        "origin",
        [
            "http://localhost",
            "https://localhost:8443",
            "http://127.0.0.1:6274",
            "http://127.1.2.3",
            "https://127.0.0.1",
            "http://[::1]",
            "http://[::1]:6274",
        ],
    )
    async def test_loopback_origin_is_echoed(self, origin):
        assert await _allowed_origins(_open_server().http_app(), origin) == (origin, origin)

    @pytest.mark.parametrize(
        "origin",
        [
            "http://localhost.evil.example",
            "http://127.0.0.1.evil.example",
            "http://evil.example:3030",
            "null",
        ],
    )
    async def test_lookalike_origin_gets_nothing(self, origin):
        assert await _allowed_origins(_open_server().http_app(), origin) == (None, None)

    async def test_strict_guard_argument_allows_any_origin(self):
        app = _open_server().http_app(host_origin_protection=True, allowed_hosts=["test"], allowed_origins=["*"])

        assert await _allowed_origins(app, _FOREIGN_ORIGIN) == ("*", "*")

    async def test_guard_argument_reaches_fastmcp(self):
        app = _open_server().http_app(host_origin_protection=True, allowed_hosts=["other"])

        assert await _unlisted_host_status(app) == 421

    async def test_strict_guard_setting_allows_any_origin(self, monkeypatch):
        monkeypatch.setattr(fastmcp.settings, "http_host_origin_protection", True)
        app = _open_server().http_app(allowed_hosts=["test"], allowed_origins=["*"])

        assert await _allowed_origins(app, _FOREIGN_ORIGIN) == ("*", "*")
        assert await _unlisted_host_status(app) == 421

    @pytest.mark.parametrize("guard", ["auto", False])
    @pytest.mark.parametrize("by", ["argument", "setting"])
    async def test_lesser_guard_allows_loopback_only(self, monkeypatch, guard, by):
        kwargs = {}
        if by == "argument":
            kwargs["host_origin_protection"] = guard
        else:
            monkeypatch.setattr(fastmcp.settings, "http_host_origin_protection", guard)
        app = _open_server().http_app(**kwargs)

        assert await _allowed_origins(app, _FOREIGN_ORIGIN) == (None, None)
        assert await _allowed_origins(app, _LOOPBACK_ORIGIN) == (_LOOPBACK_ORIGIN, _LOOPBACK_ORIGIN)

    async def test_caller_middleware_is_kept(self):
        class Teapot:
            def __init__(self, app):
                pass

            async def __call__(self, scope, receive, send):
                await Response(status_code=418)(scope, receive, send)

        app = _open_server().http_app(middleware=[Middleware(Teapot)])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get("/version")).status_code == 418

    async def test_explicit_argument_beats_the_setting(self, monkeypatch):
        monkeypatch.setattr(fastmcp.settings, "http_host_origin_protection", True)
        app = _open_server().http_app(host_origin_protection=False)

        assert await _allowed_origins(app, _FOREIGN_ORIGIN) == (None, None)


class TestExposureWarning:
    @pytest.fixture
    def recorded(self, monkeypatch) -> list[tuple[tuple, dict]]:
        """Stub FastMCP's runner so nothing listens; return the calls it received."""
        calls: list[tuple[tuple, dict]] = []

        async def record(_self, *args, **kwargs):
            calls.append((args, kwargs))

        monkeypatch.setattr(FastMCP, "run_http_async", record)
        return calls

    async def _warnings(self, monkeypatch, caplog, *args, auth_mode=AuthMode.NONE, require_key=False, **kwargs):
        settings = dataclasses.replace(get_settings(), auth_mode=auth_mode, require_client_api_key=require_key)
        monkeypatch.setattr("mcp_kubecost.server.get_settings", lambda: settings)
        # The mcp_kubecost loggers may not propagate to caplog's root handler.
        logger = logging.getLogger("mcp_kubecost.server")
        logger.addHandler(caplog.handler)
        caplog.clear()
        try:
            # A developer's FASTMCP_LOG_LEVEL=ERROR would otherwise drop the warning.
            with caplog.at_level(logging.WARNING, logger=logger.name):
                await KubecostMCP("warn-test").run_http_async(*args, **kwargs)
        finally:
            logger.removeHandler(caplog.handler)
        # A propagating logger reaches caplog.handler twice, so count distinct records.
        records = {id(r): r for r in caplog.records if r.name == logger.name and r.levelno == logging.WARNING}
        return [r.getMessage() for r in records.values()]

    @pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "::", ""])
    async def test_warns_on_a_non_loopback_address(self, monkeypatch, caplog, recorded, host):
        messages = await self._warnings(monkeypatch, caplog, host=host)

        assert len(messages) == 1
        assert "without a login" in messages[0]

    async def test_warns_when_the_default_host_is_exposed(self, monkeypatch, caplog, recorded):
        monkeypatch.setattr(fastmcp.settings, "host", "0.0.0.0")

        assert len(await self._warnings(monkeypatch, caplog)) == 1

    async def test_strict_guard_does_not_silence_the_warning(self, monkeypatch, caplog, recorded):
        """The guard stops web pages, not a direct caller that sends an allowed Host."""
        monkeypatch.setattr(fastmcp.settings, "http_host_origin_protection", True)

        assert len(await self._warnings(monkeypatch, caplog, host="0.0.0.0")) == 1

    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "LOCALHOST", "::1"])
    async def test_silent_on_loopback(self, monkeypatch, caplog, recorded, host):
        assert await self._warnings(monkeypatch, caplog, host=host) == []

    @pytest.mark.parametrize(
        ("auth_mode", "require_key"),
        [(AuthMode.OPEN, False), (AuthMode.API_KEY, False), (AuthMode.OIDC, False), (AuthMode.NONE, True)],
    )
    async def test_silent_when_protected_or_acknowledged(self, monkeypatch, caplog, recorded, auth_mode, require_key):
        messages = await self._warnings(
            monkeypatch, caplog, host="0.0.0.0", auth_mode=auth_mode, require_key=require_key
        )

        assert messages == []

    async def test_arguments_reach_fastmcp_unchanged(self, monkeypatch, caplog, recorded):
        messages = await self._warnings(monkeypatch, caplog, False, "http", "0.0.0.0", 3999, path="/mcp")

        assert len(messages) == 1
        assert recorded == [((False, "http", "0.0.0.0", 3999), {"path": "/mcp"})]


_LISTED_ORIGIN = "https://app.example.com"
_READS = ("*", "*")
_NO_ACCESS = (None, None)


class TestBrowserCorsListedOrigins:
    """With ``auto`` and a list, the guard checks every Origin, so CORS may answer ``*``."""

    @pytest.fixture(autouse=True)
    def _settings_unset(self, monkeypatch):
        monkeypatch.setattr(fastmcp.settings, "http_host_origin_protection", None)
        monkeypatch.setattr(fastmcp.settings, "http_allowed_origins", None)

    @staticmethod
    def _app(allowed_origins: list[str] | None = None, host_origin_protection: bool | Literal["auto"] | None = "auto"):
        return _open_server().http_app(allowed_origins=allowed_origins, host_origin_protection=host_origin_protection)

    async def test_listed_by_argument(self):
        app = self._app(allowed_origins=[_LISTED_ORIGIN])

        assert await _allowed_origins(app, _LISTED_ORIGIN) == _READS

    async def test_listed_by_setting(self, monkeypatch):
        monkeypatch.setattr(fastmcp.settings, "http_allowed_origins", [_LISTED_ORIGIN])

        assert await _allowed_origins(self._app(), _LISTED_ORIGIN) == _READS

    async def test_argument_beats_the_setting(self, monkeypatch):
        monkeypatch.setattr(fastmcp.settings, "http_allowed_origins", ["https://setting.example"])
        app = self._app(allowed_origins=[_LISTED_ORIGIN])

        assert await _allowed_origins(app, "https://setting.example") == _NO_ACCESS

    @pytest.mark.parametrize(
        "origin",
        [_FOREIGN_ORIGIN, "https://app.example.com.evil.test", "https://evilexample.com", "null"],
    )
    async def test_unlisted_origin_is_refused(self, origin):
        app = self._app(allowed_origins=["https://*.example.com"])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/version", headers={"Origin": origin})

        assert response.status_code == 403
        assert await _allowed_origins(app, origin) == _NO_ACCESS

    async def test_empty_list_counts_as_a_list(self):
        app = self._app(allowed_origins=[])

        assert await _allowed_origins(app, _LOOPBACK_ORIGIN, "http://127.0.0.1:3030") == _READS
        assert await _allowed_origins(app, _FOREIGN_ORIGIN) == _NO_ACCESS

    async def test_listing_refuses_an_unlisted_loopback_page_on_another_name(self):
        app = self._app(allowed_origins=[_LISTED_ORIGIN])

        assert await _allowed_origins(app, _LOOPBACK_ORIGIN) == _NO_ACCESS

    @pytest.mark.parametrize("guard", [False, None])
    async def test_guard_off_stays_loopback_only(self, guard):
        app = self._app(host_origin_protection=guard, allowed_origins=[_LISTED_ORIGIN])

        assert await _allowed_origins(app, _LISTED_ORIGIN) == _NO_ACCESS
        assert await _allowed_origins(app, _LOOPBACK_ORIGIN) == (_LOOPBACK_ORIGIN, _LOOPBACK_ORIGIN)

    @pytest.mark.parametrize("base_url", ["http://lan-name:3030", "http://127.0.0.1:3030"])
    async def test_only_listed_foreign_origins_can_read(self, base_url):
        """Protects the ``*`` answer if FastMCP changes its guard.

        CORS does not filter here: it relies on the guard refusing every unlisted
        foreign origin. If a FastMCP upgrade fails this test, foreign pages can
        read responses; fix CORS, do not relax the assertion.
        """
        listed = [
            "https://app.example.com",
            "https://a.corp.example",
            "https://ports.example",
            "https://ports.example:8443",
        ]
        unlisted = [
            "https://app.example.com:8443",
            "http://app.example.com",
            "https://app.example.com.evil.test",
            "https://a.corp.example.evil.test",
            "https://evilcorp.example",
            "http://evil.example",
            "http://evil.example:3030",
            "http://lan-name.evil.test:3030",
            "http://localhost.evil.example",
            "http://127.0.0.1.evil.example",
            "null",
        ]
        app = self._app(
            allowed_origins=["https://app.example.com:443", "https://*.corp.example", "https://ports.example:*"]
        )

        readable = [o for o in listed + unlisted if await _allowed_origins(app, o, base_url) != _NO_ACCESS]

        assert readable == listed
