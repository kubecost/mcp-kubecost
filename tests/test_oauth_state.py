"""Tests for deleting expired OAuth sign-in state."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastmcp import Client
from key_value.aio._utils.time_to_live import now
from starlette.applications import Starlette

from mcp_kubecost.config.oidc import MCP_PATH, OAUTH_PREFIX, KubecostProxyMixin
from mcp_kubecost.oauth_state import STATE_CULL_INTERVAL_SECONDS, cull_periodically, with_state_cleanup
from tests.test_oidc import _real_entra_proxy, _real_proxy

_REDIRECT_URI = "http://127.0.0.1:41234/callback"


async def _start_sign_in(proxy: KubecostProxyMixin) -> str:
    """Register, authorize and open the consent page without signing in; return the client id."""
    transport = httpx.ASGITransport(app=Starlette(routes=proxy.get_routes(MCP_PATH)))
    async with httpx.AsyncClient(transport=transport, base_url="https://mcp.example") as http:
        registration = await http.post(f"{OAUTH_PREFIX}/register", json={"redirect_uris": [_REDIRECT_URI]})
        client_id = registration.json()["client_id"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 43).digest()).rstrip(b"=").decode()
        authorization = await http.get(
            f"{OAUTH_PREFIX}/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": _REDIRECT_URI,
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        consent_url = urlparse(authorization.headers["location"])
        assert parse_qs(consent_url.query)["txn_id"]
        assert (await http.get(f"{consent_url.path}?{consent_url.query}")).status_code == 200
    return client_id


def _entries(storage_dir: Path) -> dict[str, int]:
    """Stored entries per collection; its directory is named ``S_<collection>-<hash>``."""
    return {
        path.name.removeprefix("S_").rsplit("-", 1)[0]: len(list(path.glob("*.json")))
        for path in storage_dir.iterdir()
        if path.is_dir()
    }


class TestCullOfStoredState:
    @pytest.mark.parametrize("make_proxy", [_real_proxy, _real_entra_proxy])
    async def test_removes_expired_entries_and_keeps_live_ones(self, tmp_path: Path, make_proxy):
        proxy = make_proxy(tmp_path)
        client_id = await _start_sign_in(proxy)
        written = _entries(tmp_path)
        assert written == {"mcp_oauth_proxy_clients": 1, "mcp_oauth_transactions": 1, "mcp_consent_csrf_tokens": 1}

        await proxy.state_store.cull()
        assert _entries(tmp_path) == written

        later = now() + timedelta(hours=1)
        with patch("key_value.aio._utils.managed_entry.now", return_value=later):
            await proxy.state_store.cull()

        # A registration has no expiry; it must survive and still decrypt.
        assert _entries(tmp_path) == {
            "mcp_oauth_proxy_clients": 1,
            "mcp_oauth_transactions": 0,
            "mcp_consent_csrf_tokens": 0,
        }
        assert await proxy.get_client(client_id) is not None


class TestCullPeriodically:
    async def test_a_failed_cull_is_logged_and_retried_after_the_interval(self, caplog: pytest.LogCaptureFixture):
        store = MagicMock()
        store.cull = AsyncMock(side_effect=[OSError("disk gone"), None])
        sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])

        with caplog.at_level(logging.WARNING, logger="mcp_kubecost.oauth_state"), pytest.raises(asyncio.CancelledError):
            await cull_periodically(store, sleep=sleep)

        assert store.cull.await_count == 2
        assert [call.args for call in sleep.await_args_list] == [(STATE_CULL_INTERVAL_SECONDS,)] * 2
        assert caplog.text.count("Could not delete expired sign-in state") == 1
        assert "disk gone" in caplog.text


class TestWithStateCleanup:
    async def test_culls_while_the_lifespan_is_open_and_cancels_on_exit(self):
        started = asyncio.Event()
        events: list[str] = []

        async def cull() -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                events.append("cull cancelled")
                raise

        @asynccontextmanager
        async def lifespan(server: str) -> AsyncGenerator[dict[str, str]]:
            yield {"server": server}
            events.append("inner closed")

        store = MagicMock()
        store.cull = cull

        # The timeout turns a shutdown that never returns into a failure.
        async with asyncio.timeout(1):
            async with with_state_cleanup(lifespan, store)("srv") as state:
                assert state == {"server": "srv"}
                await started.wait()

        assert events == ["cull cancelled", "inner closed"]

    async def test_server_culls_its_sign_in_state_at_startup(self, tmp_path: Path):
        from mcp_kubecost.server import create_server

        proxy = _real_proxy(tmp_path)
        culled = asyncio.Event()

        with (
            patch("mcp_kubecost.server.create_oidc_provider", return_value=proxy),
            patch.object(proxy.state_store, "cull", AsyncMock(side_effect=culled.set)),
        ):
            async with asyncio.timeout(10):
                async with Client(create_server("t")):
                    await culled.wait()
