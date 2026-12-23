"""Main MCP server entry point."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import sys
import time
from argparse import ArgumentParser
from collections.abc import Callable
from importlib.metadata import version as pkg_version
from typing import Literal
from urllib.parse import urlparse

# Disable FastMCP banner before importing FastMCP
os.environ["FASTMCP_SHOW_SERVER_BANNER"] = "false"

from dotenv import load_dotenv

# Load .env before any mcp_kubecost import — _common.py calls get_settings() at module
# body level, so the cache must be populated from a fully-loaded environment.
load_dotenv(".env")

import fastmcp  # noqa: E402
from fastmcp import FastMCP  # noqa: E402
from fastmcp.server.middleware.rate_limiting import RateLimitingMiddleware  # noqa: E402
from mcp.server.streamable_http import MCP_PROTOCOL_VERSION_HEADER, MCP_SESSION_ID_HEADER  # noqa: E402
from starlette.middleware import Middleware  # noqa: E402
from starlette.middleware.cors import CORSMiddleware  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse, Response  # noqa: E402

from mcp_kubecost.branding import FAVICON_MEDIA_TYPE, FAVICON_PNG, KUBECOST_WEBSITE_URL, server_icons  # noqa: E402
from mcp_kubecost.client import (  # noqa: E402
    kubecost_client_lifespan,
    require_direct_transport_config,
)
from mcp_kubecost.config.oidc import create_oidc_provider  # noqa: E402
from mcp_kubecost.config.settings import (  # noqa: E402
    AuthMode,
    Settings,
    apply_http_rich_logging,
    get_settings,
)
from mcp_kubecost.errors import ConfigError  # noqa: E402
from mcp_kubecost.middleware import ToolConcurrencyLimitMiddleware  # noqa: E402
from mcp_kubecost.skills import register_all_skills  # noqa: E402
from mcp_kubecost.telemetry import log_telemetry_status  # noqa: E402
from mcp_kubecost.tools.kubecost_tools import register_kubecost_tools  # noqa: E402

_SERVER_INSTRUCTIONS = (
    # ── Cost entry points (≤512-char Codex prefix ends here) ──────────────────
    "Read-only Kubecost MCP server. "
    "Cost entry points: kubecost_get_workload_costs (allocation by cluster/namespace/pod/label), "
    "kubecost_get_cost_comparison (period-over-period diff for spike investigation), "
    "kubecost_get_savings_overview (ranked summary of all savings categories — start here for any savings question), "
    "kubecost_list_windows (valid time windows). "
    # ── Sizing drill-downs ─────────────────────────────────────────────────────
    "Sizing: kubecost_get_container_sizing (CPU/RAM rightsizing candidates and undersized reliability findings), "
    "kubecost_get_cluster_rightsizing (node group scale-in/out; the realization step after container sizing), "
    "kubecost_get_pv_sizing (over-provisioned PVCs), "
    "kubecost_get_quota_sizing (namespace ResourceQuota governance). "
    # ── Waste drill-downs ──────────────────────────────────────────────────────
    "Waste: kubecost_get_abandoned_workloads (idle pods by network traffic), "
    "kubecost_get_local_disk_savings (underutilized node-local disks), "
    "kubecost_get_unclaimed_volumes (unbound PersistentVolumes). "
    # ── Guided workflows ───────────────────────────────────────────────────────
    "Prompts for guided workflows: kubecost_explore_costs, kubecost_explore_cost_comparison, "
    "kubecost_explore_top_spenders, kubecost_explore_cost_trend, kubecost_explore_container_sizing, "
    "kubecost_review_rightsizing, kubecost_guide_container_sizing, kubecost_explore_abandoned_workloads."
)


# Browser clients (MCP Inspector in direct mode, any in-page MCP client) send
# `Authorization` and `mcp-session-id` on /mcp, which makes every request a
# preflighted one. The Streamable HTTP transport answers only GET/POST/DELETE,
# so an unhandled OPTIONS returns 405 with no CORS headers and the client never
# gets to send the real request. The MCP SDK wraps the OAuth routes in its own
# CORS middleware but allows only `mcp-protocol-version` there, so token
# requests using HTTP Basic client auth are blocked the same way.
#
# Credentials stay off: no client needs a cookie. Which origins may read a
# response depends on what protects the server:
#
# - With a FastMCP auth provider (OIDC), any origin. The caller has to present a
#   bearer token in the header, which a foreign page does not have.
# - With the strict Host/Origin guard (``True``), any origin. The guard rejects
#   an unlisted origin before CORS is reached.
# - Otherwise, loopback origins only. Without a login, being able to reach the
#   server is the only authority there is, and a page on any site can reach it
#   through the visitor's browser, so a foreign page must not read the answers.
#   ``api_key`` is in this group: it sets no auth provider, and ``X-API-KEY`` is
#   not in ``allow_headers``, so cross-origin browser clients could not send it
#   anyway.
#
# `www-authenticate` is exposed because that is where the client reads the
# `resource_metadata` URL that starts OAuth discovery.
_LOOPBACK_ORIGIN_REGEX = r"https?://(localhost|127\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|\[::1\])(:[0-9]{1,5})?"


def _browser_cors(*, allow_any_origin: bool) -> Middleware:
    """CORS middleware for the HTTP app; Starlette full-matches the regex."""
    return Middleware(
        CORSMiddleware,
        allow_origins=["*"] if allow_any_origin else [],
        allow_origin_regex=None if allow_any_origin else _LOOPBACK_ORIGIN_REGEX,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Accept",
            "Last-Event-ID",
            MCP_SESSION_ID_HEADER,
            MCP_PROTOCOL_VERSION_HEADER,
        ],
        expose_headers=[MCP_SESSION_ID_HEADER, "WWW-Authenticate"],
        max_age=600,
    )


def _is_loopback_host(host: str) -> bool:
    """True for ``localhost`` or a loopback IP address; anything else is not."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _warn_if_key_sent_over_plain_http(settings: Settings) -> None:
    """Warn when a Kubecost API key would cross the network unencrypted."""
    url = urlparse(settings.kubecost_base_url or "")
    sends_key = settings.KUBECOST_API_KEY is not None or settings.require_client_api_key
    if url.scheme == "http" and sends_key and not _is_loopback_host(url.hostname or ""):
        logger.warning(
            "KUBECOST_BASE_URL uses plain http, so any Kubecost API key is sent unencrypted. Use an https address."
        )


# ---------------------------------------------------------------------------
# DCR rate-limiting ASGI middleware
# ---------------------------------------------------------------------------
# The FastMCP RateLimitingMiddleware added in create_server() is MCP-message
# middleware and never sees plain HTTP OAuth routes such as
# POST /oauth/mcp/register. Registration is unauthenticated and writes one
# encrypted file per unique metadata set to OIDC_STORAGE_PATH, so without a
# limit a single caller can fill the storage volume.
#
# One process-wide bucket bounds registration throughput without tracking client IPs.
# This slows storage abuse; it does not bound cumulative storage growth.
_DCR_GLOBAL_PER_MINUTE = 120
_DCR_GLOBAL_BURST = 60
_DCR_REGISTER_PATH = "/oauth/mcp/register"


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


class _DcrRateLimiter:
    """One process-wide token bucket for POST /oauth/mcp/register."""

    def __init__(
        self,
        *,
        global_per_minute: float = _DCR_GLOBAL_PER_MINUTE,
        global_burst: int = _DCR_GLOBAL_BURST,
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


_dcr_limiter = _DcrRateLimiter()

_DCR_429_BODY = json.dumps(
    {
        "error": "rate_limited",
        "error_description": "Too many client registration requests; retry after 60 seconds",
    }
).encode()


class _DcrRateLimitMiddleware:
    """ASGI middleware that rate-limits POST /oauth/mcp/register per server process."""

    def __init__(self, app, limiter: _DcrRateLimiter | None = None) -> None:
        self._app = app
        self._limiter = limiter or _dcr_limiter

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "http" and scope.get("method") == "POST" and scope.get("path") == _DCR_REGISTER_PATH:
            if not self._limiter.allow():
                logger.warning("Rate-limited POST %s", _DCR_REGISTER_PATH)
                await send(
                    {
                        "type": "http.response.start",
                        "status": 429,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"retry-after", b"60"),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": _DCR_429_BODY, "more_body": False})
                return
        await self._app(scope, receive, send)


class KubecostMCP(FastMCP):
    """FastMCP that applies browser CORS to the whole HTTP app and warns on exposure.

    Overriding ``http_app`` rather than passing ``middleware=`` at startup is
    what makes this reach the deployed server: the container runs ``fastmcp
    run`` (see ``otel_entrypoint``), which builds the app itself and offers no
    way to inject ASGI middleware. ``run_http_async`` is overridden because it
    is where the bind address is known.
    """

    def http_app(
        self,
        *args,
        middleware: list[Middleware] | None = None,
        host_origin_protection: bool | Literal["auto"] | None = None,
        **kwargs,
    ):
        guard = host_origin_protection
        if guard is None:
            guard = fastmcp.settings.http_host_origin_protection
        # ``is True``: "auto" is truthy but does not reject foreign origins on every bind.
        extra: list[Middleware] = [_browser_cors(allow_any_origin=self.auth is not None or guard is True)]
        if get_settings().auth_mode == AuthMode.OIDC:
            extra.append(Middleware(_DcrRateLimitMiddleware))
        return super().http_app(
            *args,
            middleware=[*extra, *(middleware or [])],
            host_origin_protection=host_origin_protection,
            **kwargs,
        )

    async def run_http_async(
        self,
        show_banner: bool = True,
        transport: Literal["http", "streamable-http", "sse"] = "http",
        host: str | None = None,
        port: int | None = None,
        *args,
        **kwargs,
    ) -> None:
        settings = get_settings()
        bind_host = host if host is not None else fastmcp.settings.host
        # require_client_api_key is documented as equivalent to AUTH_MODE=api_key.
        if (
            settings.auth_mode is AuthMode.NONE
            and not settings.require_client_api_key
            and not _is_loopback_host(bind_host)
        ):
            logger.warning(
                "Listening on %r without a login: anyone who can reach this address can call every tool. "
                "Set AUTH_MODE to oidc or api_key, or to open to acknowledge the exposure.",
                bind_host,
            )
        await super().run_http_async(show_banner, transport, host, port, *args, **kwargs)


def create_server(server_name) -> FastMCP:
    """Create and configure FastMCP with tools, prompts, and resources."""

    # This is the standalone entry point, so nothing has installed an HTTP
    # backend: KUBECOST_BASE_URL has to be present and valid before any tool is
    # reachable. Embedding hosts skip this path entirely.
    require_direct_transport_config()

    # Build OIDC auth provider (None when OIDC is not enabled)
    auth = create_oidc_provider()
    settings = get_settings()
    _warn_if_key_sent_over_plain_http(settings)

    # Create the MCP server instance
    mcp = KubecostMCP(
        name=server_name,
        version=version,
        instructions=_SERVER_INSTRUCTIONS,
        on_duplicate="error",
        strict_input_validation=True,
        auth=auth,
        lifespan=kubecost_client_lifespan,
        # FastMCP reads these off the server instance when it renders the OAuth
        # consent screen: the icon becomes the page logo and the name becomes a
        # link to the website. See mcp_kubecost.branding for the rest of the theme.
        icons=server_icons(),
        website_url=KUBECOST_WEBSITE_URL,
    )
    mcp.add_middleware(
        RateLimitingMiddleware(
            max_requests_per_second=settings.rate_limit_requests_per_second,
            burst_capacity=settings.rate_limit_burst_capacity,
            global_limit=True,
        )
    )
    mcp.add_middleware(
        ToolConcurrencyLimitMiddleware(settings.max_concurrent_tool_calls, settings.tool_call_timeout_seconds)
    )

    # Register all toolsets
    register_kubecost_tools(mcp, enable_view_id_support=settings.enable_view_id_support)

    # Register skills (MCP prompts — IDE-agnostic workflow guidance)
    register_all_skills(mcp)

    return mcp


# When using the fastmcp cli, all project wide initialization must be outside the main() function.
# load_dotenv(".env") is called early in this file, before mcp_kubecost imports, so that
# get_settings()'s lru_cache is populated from the fully-loaded environment.
apply_http_rich_logging()  # HTTP: fastmcp.settings.enable_rich_logging = False
import mcp_kubecost.logging_fastmcp  # noqa: E402,F401 -- must follow load_dotenv so FASTMCP_LOG_LEVEL is set

logger = logging.getLogger(__name__)

settings = get_settings()
logging.getLogger("mcp_kubecost").setLevel(getattr(logging, settings.log_level, logging.INFO))
if logger.isEnabledFor(logging.DEBUG):
    logger.debug("Effective settings:\n%s", json.dumps(settings.to_loggable_dict(), indent=2))
mcp_server_name = os.getenv("MCP_SERVER_NAME", "mcp-kubecost")
os.environ["FASTMCP_SHOW_SERVER_BANNER"] = "false"
version = pkg_version(distribution_name="mcp-kubecost")

logger.info(f"Starting kubecost mcp version: {version}")
log_telemetry_status()
try:
    mcp = create_server(mcp_server_name)
except ConfigError as exc:
    logger.error("%s", exc)
    sys.exit(1)


@mcp.custom_route("/health", methods=["GET"])
async def health_endpoint(_request: Request) -> JSONResponse:
    """Unauthenticated process-up check for Kubernetes probes. Does not call Kubecost.

    Uvicorn access logs for this path are dropped — probe traffic is too noisy.
    """
    return JSONResponse({"status": "ok"})


@mcp.custom_route("/version", methods=["GET"])
async def version_endpoint(_request: Request) -> JSONResponse:
    try:
        v = pkg_version("mcp-kubecost")
    except Exception:
        v = "unknown"
    return JSONResponse({"version": v})


@mcp.custom_route("/favicon.ico", methods=["GET"])
async def favicon_endpoint(_request: Request) -> Response:
    """Serve the Kubecost mark so browsers stop 404ing on the implicit favicon.

    The branded OAuth pages declare the icon inline and never request this, but
    FastMCP also returns a few bare HTML fragments with no ``<head>`` to inject
    into, and a browser pointed at ``/mcp`` or any 404 asks for ``/favicon.ico``
    too. Unauthenticated, like ``/health`` and ``/version`` — it is a logo, and
    the request arrives before any OAuth flow completes.

    Content type is PNG despite the ``.ico`` path; browsers honour the header
    rather than the extension. MCP clients do not use this route; they read ``serverInfo.icons``.
    """
    return Response(
        content=FAVICON_PNG,
        media_type=FAVICON_MEDIA_TYPE,
        # Immutable content, so let browsers stop asking. Public: no auth, no secrets.
        headers={"Cache-Control": "public, max-age=86400"},
    )


def main() -> None:
    """Main entry point for the mcp-kubecost command."""
    # This is only used when not using fastmcp cli.

    parser: ArgumentParser = ArgumentParser()
    parser.add_argument("--version", action="version", version=f"%(prog)s {version}")
    parser.parse_args()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logger.error("Unhandled exception in main", exc_info=True)
        sys.exit(1)
