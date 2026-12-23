"""Tests for OIDC provider construction and access-token shape detection."""

from __future__ import annotations

import base64
import inspect
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastmcp.server.auth.cimd import CIMDClientManager, CIMDDocument, CIMDFetchError
from fastmcp.server.auth.oauth_proxy.models import InvalidRedirectUriError, ProxyDCRClient, UpstreamTokenSet
from fastmcp.server.auth.oidc_proxy import OIDCConfiguration, OIDCProxy
from fastmcp.server.auth.providers.azure import AzureProvider
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.auth.redirect_validation import validate_redirect_uri
from key_value.aio.adapters.pydantic import PydanticAdapter
from key_value.aio.errors.wrappers import DecryptionError
from key_value.aio.stores.filetree import (
    FileTreeStore,
    FileTreeV1CollectionSanitizationStrategy,
    FileTreeV1KeySanitizationStrategy,
)
from key_value.aio.stores.memory import MemoryStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.provider import AuthorizationParams, RegistrationError
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl
from starlette.applications import Starlette
from starlette.routing import Route

from mcp_kubecost.config.oidc import (
    MCP_PATH,
    OAUTH_CALLBACK_PATH,
    OAUTH_PREFIX,
    AdaptiveOidcProxy,
    AdaptiveTokenVerifier,
    KubecostEntraProvider,
    _parse_entra_issuer,
    _parse_entra_scopes,
    create_oidc_provider,
    looks_like_jwt,
)
from mcp_kubecost.config.settings import AuthMode, Settings
from mcp_kubecost.errors import ConfigError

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

_OIDC = dict(
    auth_mode=AuthMode.OIDC,
    oidc_issuer_url="https://idp.example/.well-known/openid-configuration",
    oidc_client_id="client",
    oidc_client_secret="secret",
    external_url="https://mcp.example",
    oidc_storage_path="/tmp/mcp-kubecost-test-oauth",
    oidc_jwt_signing_key="j" * 32,
    oidc_storage_encryption_key=Fernet.generate_key().decode(),
)


def _settings(**overrides: Any) -> Settings:
    return Settings(**{**_SETTINGS, **overrides})


def _b64url(data: dict[str, Any]) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwt() -> str:
    return f"{_b64url({'alg': 'RS256', 'typ': 'JWT'})}.{_b64url({'sub': 'user'})}.sig"


def _token_set(*, access: str, id_token: str | None = None) -> UpstreamTokenSet:
    raw: dict[str, Any] = {}
    if id_token is not None:
        raw["id_token"] = id_token
    return UpstreamTokenSet(
        upstream_token_id="u1",
        access_token=access,
        refresh_token=None,
        refresh_token_expires_at=None,
        expires_at=1_000_000_000.0,
        token_type="Bearer",
        scope="openid profile",
        client_id="mcp-client",
        created_at=0.0,
        raw_token_data=raw,
    )


def _uninitialized_proxy() -> AdaptiveOidcProxy:
    """Return an AdaptiveOidcProxy bypassing __init__ for unit-testing individual methods.

    Tests that call _get_verification_token must set _logged_opaque on the instance
    themselves (or accept AttributeError) because __init__ is skipped.
    The ContextVar _verify_id_token is task-local, so _uses_alternate_verification()
    reads whatever the current task's _get_verification_token call last wrote.
    """
    proxy = AdaptiveOidcProxy.__new__(AdaptiveOidcProxy)
    proxy._logged_opaque = False  # normally set by __init__
    return proxy


def _dcr_proxy(
    *,
    dcr_client_id_key: str = "storage-key",
    allowed_redirect_uris: list[str] | None = None,
) -> AdaptiveOidcProxy:
    """Return a proxy wired for register_client only, bypassing __init__.

    A real __init__ fetches the IdP discovery document over the network. Only
    the attributes OAuthProxy.register_client touches are supplied here.
    """
    proxy = AdaptiveOidcProxy.__new__(AdaptiveOidcProxy)
    proxy._dcr_client_id_key = dcr_client_id_key.encode()
    proxy._allowed_client_redirect_uris = allowed_redirect_uris
    proxy._default_scope_str = "openid profile"
    proxy._cimd_manager = None  # get_client skips CIMD refresh
    proxy._upstream_client_id = "upstream-client-id"  # needed by OAuthProxy.get_client fallback
    # FastMCP 4's register_client consults this to decide whether registered clients may
    # present the SEP-990 jwt-bearer (ID-JAG) grant. We do not configure identity
    # assertion, so None is the production value.
    proxy._identity_assertion = None
    proxy._client_registration_ttl_seconds = None  # FastMCP 4.2: no TTL is the production default
    proxy._storage_dir = Path("/tmp/mcp-kubecost-test-oauth")  # named in DecryptionError logs
    proxy._client_store = PydanticAdapter[ProxyDCRClient](
        key_value=MemoryStore(),
        pydantic_model=ProxyDCRClient,
        default_collection="mcp-oauth-proxy-clients",
        raise_on_validation_error=True,
    )
    return proxy


def _dcr_request(body: dict) -> MagicMock:
    """Mock a Starlette Request for the SDK's RegistrationHandler.

    MCP SDK v2 reads ``await request.body()`` and validates the raw JSON; v1 read
    ``await request.json()``. Set both so the mock does not depend on which one the
    handler happens to call.
    """
    request = MagicMock()
    request.body = AsyncMock(return_value=json.dumps(body).encode())
    request.json = AsyncMock(return_value=body)
    return request


class TestFixedPublicRoutes:
    @staticmethod
    async def _endpoint(_request):
        return None

    def test_mounts_operational_and_discovery_routes_without_rewrites(self):
        parent_routes = [
            Route("/.well-known/oauth-authorization-server", self._endpoint, methods=["GET"]),
            Route("/.well-known/oauth-protected-resource/mcp", self._endpoint, methods=["GET"]),
            Route("/authorize", self._endpoint, methods=["GET", "POST"]),
            Route("/token", self._endpoint, methods=["POST"]),
            Route("/register", self._endpoint, methods=["POST"]),
            Route("/revoke", self._endpoint, methods=["POST"]),
            Route("/callback", self._endpoint, methods=["GET"]),
            Route("/consent", self._endpoint, methods=["GET", "POST"]),
        ]
        proxy = _uninitialized_proxy()

        with patch.object(OIDCProxy, "get_routes", return_value=parent_routes) as get_routes:
            routes = proxy.get_routes(MCP_PATH)

        get_routes.assert_called_once_with(MCP_PATH)
        assert [route.path for route in routes] == [
            "/.well-known/oauth-authorization-server/oauth/mcp",
            "/.well-known/openid-configuration/oauth/mcp",
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration",
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-protected-resource",
            "/oauth/mcp/authorize",
            "/oauth/mcp/token",
            "/oauth/mcp/register",
            "/oauth/mcp/revoke",
            "/oauth/mcp/callback",
            "/oauth/mcp/consent",
        ]

    def test_root_aliases_serve_the_same_documents(self):
        """A root probe must get the real endpoints, not a 404 that sends the
        client on to the MCP SDK's default `/authorize`, which is not mounted."""
        parent_routes = [
            Route("/.well-known/oauth-authorization-server", self._endpoint, methods=["GET"]),
            Route("/.well-known/oauth-protected-resource/mcp", self._endpoint, methods=["GET"]),
        ]
        proxy = _uninitialized_proxy()

        with patch.object(OIDCProxy, "get_routes", return_value=parent_routes):
            by_path = {route.path: route for route in proxy.get_routes(MCP_PATH)}

        for alias, advertised in (
            ("/.well-known/oauth-authorization-server", "/.well-known/oauth-authorization-server/oauth/mcp"),
            ("/.well-known/openid-configuration", "/.well-known/openid-configuration/oauth/mcp"),
            ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"),
        ):
            assert by_path[alias].endpoint is by_path[advertised].endpoint

    def test_rejects_a_different_mcp_path(self):
        proxy = _uninitialized_proxy()
        with pytest.raises(ConfigError, match="fixed at /mcp"):
            proxy.get_routes("/custom")


class TestCreateOidcProvider:
    def test_none_when_auth_disabled(self):
        assert create_oidc_provider(_settings()) is None

    def test_installs_kubecost_page_branding(self, tmp_path):
        with (
            patch("mcp_kubecost.config.oidc.AdaptiveOidcProxy"),
            patch("mcp_kubecost.config.oidc.install_oauth_page_branding") as install,
        ):
            create_oidc_provider(_settings(**{**_OIDC, "oidc_storage_path": str(tmp_path)}))
        install.assert_called_once()

    @pytest.mark.parametrize("auth_mode", [AuthMode.NONE, AuthMode.OPEN, AuthMode.API_KEY])
    def test_no_page_branding_without_oidc(self, auth_mode):
        """The other auth modes serve no browser-facing OAuth pages, so leave FastMCP alone."""
        with patch("mcp_kubecost.config.oidc.install_oauth_page_branding") as install:
            assert create_oidc_provider(_settings(auth_mode=auth_mode)) is None
        install.assert_not_called()

    def test_uses_encrypted_file_storage_and_remembered_consent(self, tmp_path):
        with patch("mcp_kubecost.config.oidc.AdaptiveOidcProxy") as proxy:
            create_oidc_provider(_settings(**{**_OIDC, "oidc_storage_path": str(tmp_path)}))
        kwargs = proxy.call_args.kwargs
        assert isinstance(kwargs["client_storage"], FernetEncryptionWrapper)
        assert isinstance(kwargs["client_storage"].key_value, FileTreeStore)
        assert kwargs["jwt_signing_key"] == _OIDC["oidc_jwt_signing_key"]
        assert kwargs["require_authorization_consent"] == "remember"
        assert kwargs["base_url"] == f"https://mcp.example{OAUTH_PREFIX}"
        assert kwargs["resource_base_url"] == "https://mcp.example"
        assert kwargs["redirect_path"] == OAUTH_CALLBACK_PATH
        assert kwargs["allowed_client_redirect_uris"] is None
        assert kwargs["dcr_client_id_key"] == _OIDC["oidc_storage_encryption_key"]
        assert "verify_id_token" not in kwargs
        # _install_adaptive_verifier is now called from AdaptiveOidcProxy.__init__,
        # not from create_oidc_provider, so no explicit call assertion needed here.

    def test_forwards_restricted_client_redirects(self, tmp_path):
        redirects = ["http://localhost:*", "https://client.example/callback"]
        with patch("mcp_kubecost.config.oidc.AdaptiveOidcProxy") as proxy:
            create_oidc_provider(
                _settings(
                    **{
                        **_OIDC,
                        "oidc_allowed_client_redirect_uris": redirects,
                        "oidc_storage_path": str(tmp_path),
                    }
                )
            )
        assert proxy.call_args.kwargs["allowed_client_redirect_uris"] == redirects

    def test_forwards_explicit_empty_client_redirect_list(self, tmp_path):
        with patch("mcp_kubecost.config.oidc.AdaptiveOidcProxy") as proxy:
            create_oidc_provider(
                _settings(
                    **{
                        **_OIDC,
                        "oidc_allowed_client_redirect_uris": [],
                        "oidc_storage_path": str(tmp_path),
                    }
                )
            )
        assert proxy.call_args.kwargs["allowed_client_redirect_uris"] == []

    async def test_encrypted_file_storage_survives_reopen(self, tmp_path):
        settings = _settings(**{**_OIDC, "oidc_storage_path": str(tmp_path)})
        with patch("mcp_kubecost.config.oidc.AdaptiveOidcProxy") as proxy:
            create_oidc_provider(settings)

        storage = proxy.call_args.kwargs["client_storage"]
        value = {"access_token": "super-secret-token", "scope": "openid"}
        await storage.put("client-1", value, collection="oauth-clients")

        stored_bytes = b"".join(path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())
        assert b"super-secret-token" not in stored_bytes

        reopened_file_store = FileTreeStore(
            data_directory=tmp_path,
            key_sanitization_strategy=FileTreeV1KeySanitizationStrategy(tmp_path),
            collection_sanitization_strategy=FileTreeV1CollectionSanitizationStrategy(tmp_path),
        )
        encryption_key = settings.oidc_storage_encryption_key
        assert encryption_key is not None
        reopened_storage = FernetEncryptionWrapper(
            reopened_file_store,
            fernet=Fernet(encryption_key.encode()),
        )
        assert await reopened_storage.get("client-1", collection="oauth-clients") == value

    def test_api_key_mode_does_not_build_proxy(self):
        with patch("mcp_kubecost.config.oidc.AdaptiveOidcProxy") as proxy:
            assert create_oidc_provider(_settings(auth_mode=AuthMode.API_KEY)) is None
        proxy.assert_not_called()

    def test_init_failure_is_config_error_not_traceback(self, tmp_path):
        with patch(
            "mcp_kubecost.config.oidc.AdaptiveOidcProxy",
            side_effect=ValueError("expected value at line 1 column 1"),
        ):
            try:
                create_oidc_provider(_settings(**{**_OIDC, "oidc_storage_path": str(tmp_path)}))
            except ConfigError as exc:
                assert "OIDC provider initialization failed" in str(exc)
                assert "HTML" in str(exc)
            else:
                raise AssertionError("expected ConfigError")

    def test_tls_verification_failure_hint_names_the_trust_store(self, tmp_path):
        """A failed handshake fetched nothing, so the hint must not blame the response body."""
        import ssl

        failure = ssl.SSLCertVerificationError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate"
        )
        transport_error = type("ConnectError", (Exception,), {})("handshake failed")
        transport_error.__cause__ = failure
        with patch("mcp_kubecost.config.oidc.AdaptiveOidcProxy", side_effect=transport_error):
            with pytest.raises(ConfigError) as caught:
                create_oidc_provider(_settings(**{**_OIDC, "oidc_storage_path": str(tmp_path)}))
        message = str(caught.value)
        assert "trust store" in message
        assert "ca-trust/source/anchors" in message
        assert "HTML" not in message

    def test_connect_failure_hint_names_egress(self, tmp_path):
        with patch(
            "mcp_kubecost.config.oidc.AdaptiveOidcProxy",
            side_effect=OSError("[Errno -2] Name or service not known"),
        ):
            with pytest.raises(ConfigError) as caught:
                create_oidc_provider(_settings(**{**_OIDC, "oidc_storage_path": str(tmp_path)}))
        message = str(caught.value)
        assert "egress" in message
        assert "HTML" not in message

    def test_invalid_storage_encryption_key_is_config_error(self, tmp_path):
        with pytest.raises(ConfigError, match="OIDC provider initialization failed"):
            create_oidc_provider(
                _settings(
                    **{
                        **_OIDC,
                        "oidc_storage_path": str(tmp_path),
                        "oidc_storage_encryption_key": "not-a-fernet-key",
                    }
                )
            )

    def test_ephemeral_keys_wipe_storage_on_startup(self, tmp_path):
        # Write a sentinel file simulating state from a previous run
        (tmp_path / "stale.json").write_text("old state")

        with patch("mcp_kubecost.config.oidc.AdaptiveOidcProxy"):
            create_oidc_provider(
                _settings(
                    **{
                        **_OIDC,
                        "oidc_storage_path": str(tmp_path),
                        "oidc_ephemeral_keys": True,
                    }
                )
            )

        assert not (tmp_path / "stale.json").exists()


class TestIdempotentClientRegistration:
    """A client that registers twice with the same metadata must get one identity.

    The SDK mints a fresh uuid4 per /register. When an MCP client opens two
    connections at once, both register against the same loopback callback port,
    and the authorization code minted for one is redeemed by the other — a
    client ID mismatch that 401s the token exchange after the browser has
    already reported success.
    """

    @staticmethod
    def _metadata(redirect_uri: str = "http://127.0.0.1:33418/callback") -> OAuthClientInformationFull:
        """Registration metadata as the SDK handler hands it to register_client."""
        return OAuthClientInformationFull(
            client_id=str(uuid4()),  # the uuid4 the SDK mints per /register call
            client_secret=None,
            redirect_uris=[AnyUrl(redirect_uri)],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope="openid profile",
            token_endpoint_auth_method="none",
        )

    async def test_same_metadata_yields_one_client_id(self):
        proxy = _dcr_proxy()
        first, second = self._metadata(), self._metadata()

        await proxy.register_client(first)
        await proxy.register_client(second)

        # Mutated in place: RegistrationHandler returns this object as the 201 body,
        # so the client only sees the derived id because of this assignment.
        assert first.client_id is not None
        assert first.client_id == second.client_id
        assert await proxy.get_client(first.client_id) is not None

    async def test_differing_redirect_uris_yield_distinct_client_ids(self):
        proxy = _dcr_proxy()
        first = self._metadata("http://127.0.0.1:33418/callback")
        second = self._metadata("http://127.0.0.1:44444/callback")

        await proxy.register_client(first)
        await proxy.register_client(second)

        assert first.client_id != second.client_id

    async def test_distinct_storage_keys_yield_distinct_client_ids(self):
        """Ids are keyed per deployment, so they are not guessable from metadata alone."""
        first, second = self._metadata(), self._metadata()

        await _dcr_proxy(dcr_client_id_key="deployment-a").register_client(first)
        await _dcr_proxy(dcr_client_id_key="deployment-b").register_client(second)

        assert first.client_id != second.client_id

    async def test_redirect_validation_still_runs(self):
        """Deriving the id must not bypass super()'s redirect-URI validation."""
        proxy = _dcr_proxy(allowed_redirect_uris=["https://client.example/callback"])

        with pytest.raises(RegistrationError):
            await proxy.register_client(self._metadata("http://127.0.0.1:33418/callback"))

    async def test_derived_id_is_uuid_shaped(self):
        """Keeps the wire format identical to the SDK's uuid4()."""
        proxy = _dcr_proxy()
        info = self._metadata()

        await proxy.register_client(info)

        assert info.client_id is not None
        assert str(UUID(info.client_id)) == info.client_id

    async def test_registration_responses_carry_the_derived_id(self):
        """The whole fix rests on RegistrationHandler returning the object it passed us.

        Driving the real SDK handler proves the derived id reaches the client in
        the 201 body, not just the in-process model. A future SDK that copies
        client_info before responding would break the fix silently, so assert it
        here rather than trusting the in-place mutation.
        """
        proxy = _dcr_proxy()
        handler = RegistrationHandler(provider=proxy, options=ClientRegistrationOptions(enabled=True))
        body = {
            "redirect_uris": ["http://127.0.0.1:33418/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "openid profile",
            "token_endpoint_auth_method": "none",
        }

        # The two concurrent /register calls seen in mcp.log.
        issued = []
        for _ in range(2):
            request = _dcr_request(body)
            response = await handler.handle(request)
            assert response.status_code == 201
            issued.append(json.loads(bytes(response.body))["client_id"])

        assert issued[0] == issued[1]


class TestRejectedAuthorizationCodeIsLogged:
    async def test_warns_when_super_rejects_the_code(self, caplog):
        proxy = AdaptiveOidcProxy.__new__(AdaptiveOidcProxy)
        client = OAuthClientInformationFull(
            client_id="client-a",
            redirect_uris=[AnyUrl("http://127.0.0.1:33418/callback")],
        )

        with patch.object(OIDCProxy, "load_authorization_code", AsyncMock(return_value=None)):
            with caplog.at_level(logging.WARNING, logger="mcp_kubecost.config.oidc"):
                assert await proxy.load_authorization_code(client, "code-issued-to-someone-else") is None

        assert "Rejected authorization code for client client-a" in caplog.text

    async def test_silent_when_the_code_is_accepted(self, caplog):
        proxy = AdaptiveOidcProxy.__new__(AdaptiveOidcProxy)
        client = OAuthClientInformationFull(
            client_id="client-a",
            redirect_uris=[AnyUrl("http://127.0.0.1:33418/callback")],
        )
        code = MagicMock()

        with patch.object(OIDCProxy, "load_authorization_code", AsyncMock(return_value=code)):
            with caplog.at_level(logging.WARNING, logger="mcp_kubecost.config.oidc"):
                assert await proxy.load_authorization_code(client, "good-code") is code

        assert "Rejected authorization code" not in caplog.text


class TestOidcProxyKwargConformance:
    """`test_uses_in_memory_client_storage` et al. patch AdaptiveOidcProxy wholesale, so a
    kwarg removed upstream would still pass those tests. Assert the kwargs we
    pass still exist on the real signature, so a FastMCP bump fails a test
    instead of failing at server startup.
    """

    def test_kwargs_still_exist_on_oidc_proxy(self):
        sig = inspect.signature(OIDCProxy.__init__)
        for kwarg in (
            "redirect_path",
            "client_storage",
            "jwt_signing_key",
            "require_authorization_consent",
            "audience",
            "allowed_client_redirect_uris",
        ):
            assert kwarg in sig.parameters, f"OIDCProxy.__init__ no longer accepts {kwarg!r}"

    def test_verification_hooks_still_exist(self):
        assert hasattr(OIDCProxy, "_get_verification_token")
        assert hasattr(OIDCProxy, "_uses_alternate_verification")

    def test_get_client_is_overridden_for_decryption_guard(self):
        # AdaptiveOidcProxy now owns get_client to catch DecryptionError and
        # return None (clean 401) instead of propagating an unhandled exception.
        assert AdaptiveOidcProxy.get_client is not OIDCProxy.get_client


class TestLooksLikeJwt:
    def test_three_part_alg_header(self):
        assert looks_like_jwt(_jwt()) is True

    def test_opaque_string(self):
        assert looks_like_jwt("opaque-ibm-access-token") is False

    def test_empty(self):
        assert looks_like_jwt("") is False

    def test_two_parts(self):
        assert looks_like_jwt("only.two") is False

    def test_three_parts_without_json_header(self):
        assert looks_like_jwt("not-json.payload.sig") is False


class TestGetVerificationToken:
    def test_jwt_access_token_is_verified(self):
        proxy = _uninitialized_proxy()
        access = _jwt()
        chosen = proxy._get_verification_token(_token_set(access=access, id_token=_jwt()))
        assert chosen == access
        assert proxy._uses_alternate_verification() is False

    def test_opaque_access_token_uses_id_token(self):
        proxy = _uninitialized_proxy()
        id_token = _jwt()
        chosen = proxy._get_verification_token(_token_set(access="opaque-token", id_token=id_token))
        assert chosen == id_token
        assert proxy._uses_alternate_verification() is True

    def test_opaque_access_token_without_id_token_returns_none(self):
        proxy = _uninitialized_proxy()
        chosen = proxy._get_verification_token(_token_set(access="opaque-token"))
        assert chosen is None
        assert proxy._uses_alternate_verification() is True


class TestInstallAdaptiveVerifier:
    def test_wraps_access_token_verifier(self):
        proxy = _uninitialized_proxy()
        access = MagicMock()
        access.required_scopes = ["openid", "profile"]
        proxy._token_validator = access
        proxy._upstream_client_id = "client"
        proxy.oidc_config = MagicMock(jwks_uri="https://idp.example/jwks", issuer="https://idp.example")
        proxy._install_adaptive_verifier()
        assert isinstance(proxy._token_validator, AdaptiveTokenVerifier)


class TestAdaptiveTokenVerifier:
    # Routing is driven by the task-local ContextVar _verify_id_token.
    # _get_verification_token sets the ContextVar as a side effect, so we call it
    # on an uninitialized proxy before asserting the verifier's routing — both
    # the proxy call and verify_token run in the same asyncio task, so the
    # ContextVar value is visible to the verifier without any extra wiring.

    async def test_routes_jwt_access_to_access_verifier(self):
        access = MagicMock()
        access.required_scopes = ["openid", "profile"]
        access.verify_token = AsyncMock(return_value="access-ok")
        id_token = MagicMock()
        id_token.verify_token = AsyncMock(return_value="id-ok")
        verifier = AdaptiveTokenVerifier(access, id_token)

        proxy = _uninitialized_proxy()
        proxy._get_verification_token(_token_set(access=_jwt(), id_token=_jwt()))
        assert await verifier.verify_token("tok") == "access-ok"
        access.verify_token.assert_awaited_once_with("tok")
        id_token.verify_token.assert_not_awaited()

    async def test_routes_opaque_to_id_token_verifier(self):
        access = MagicMock()
        access.required_scopes = ["openid", "profile"]
        access.verify_token = AsyncMock(return_value="access-ok")
        id_token = MagicMock()
        id_token.verify_token = AsyncMock(return_value="id-ok")
        verifier = AdaptiveTokenVerifier(access, id_token)

        proxy = _uninitialized_proxy()
        proxy._get_verification_token(_token_set(access="opaque", id_token=_jwt()))
        assert await verifier.verify_token("tok") == "id-ok"
        id_token.verify_token.assert_awaited_once_with("tok")
        access.verify_token.assert_not_awaited()


class TestAllowedClientRedirectUris:
    def test_open_posture_allows_ordinary_redirects_and_rejects_unsafe_schemes(self):
        assert validate_redirect_uri("https://unanticipated.example/callback", None) is True
        assert validate_redirect_uri("javascript:alert(1)", None) is False

    def test_restricted_posture_allows_configured_patterns_only(self):
        allowed = ["http://localhost:*", "https://client.example/callback"]
        assert validate_redirect_uri("http://localhost:54321/callback", allowed) is True
        assert validate_redirect_uri("https://client.example/callback", allowed) is True
        assert validate_redirect_uri("https://unanticipated.example/callback", allowed) is False

    def test_empty_restricted_list_rejects_client_redirects(self):
        assert validate_redirect_uri("https://client.example/callback", []) is False


# ---------------------------------------------------------------------------
# CIMD coverage
# ---------------------------------------------------------------------------

_OIDC_DISCOVERY = {
    "issuer": "https://idp.example",
    "authorization_endpoint": "https://idp.example/auth",
    "token_endpoint": "https://idp.example/token",
    "jwks_uri": "https://idp.example/jwks",
    "response_types_supported": ["code"],
    "subject_types_supported": ["public"],
    "id_token_signing_alg_values_supported": ["RS256"],
}


def _real_proxy(tmp_path, **overrides: Any) -> AdaptiveOidcProxy:
    """Build a fully wired AdaptiveOidcProxy with the IdP discovery fetch stubbed out.

    Unlike ``_dcr_proxy`` this runs the real ``__init__`` through
    ``create_oidc_provider``, so the CIMD manager, storage, and routes are the
    production ones.
    """
    config = OIDCConfiguration.model_validate(_OIDC_DISCOVERY)
    settings = _settings(**{**_OIDC, "oidc_storage_path": str(tmp_path), **overrides})
    with (
        patch.object(AdaptiveOidcProxy, "get_oidc_configuration", return_value=config),
        patch("mcp_kubecost.config.oidc.install_oauth_page_branding"),
    ):
        proxy = create_oidc_provider(settings)
    assert isinstance(proxy, AdaptiveOidcProxy)
    return proxy


def _cimd_client(cimd_url: str, redirect: str = "https://client.example/callback") -> ProxyDCRClient:
    return ProxyDCRClient(
        client_id=cimd_url,
        redirect_uris=[AnyUrl(redirect)],
        cimd_document=CIMDDocument(client_id=cimd_url, redirect_uris=[redirect]),
    )


class TestCIMDClientResolution:
    """CIMD client IDs are https URLs; DCR client IDs are UUID-shaped strings."""

    async def test_cimd_url_is_resolved_via_cimd_manager(self):
        proxy = _dcr_proxy()
        cimd_url = "https://client.example/.well-known/mcp-client"
        mgr = CIMDClientManager()
        mgr.get_client = AsyncMock(return_value=_cimd_client(cimd_url))
        proxy._cimd_manager = mgr

        result = await proxy.get_client(cimd_url)
        assert result is not None
        assert result.client_id == cimd_url
        mgr.get_client.assert_awaited_once_with(cimd_url)

    async def test_cimd_fetch_failure_yields_none_not_500(self):
        """A CIMDFetchError inside the manager must surface as a clean None.

        FastMCP's CIMDClientManager.get_client catches CIMDFetchError itself and
        returns None; drive the fetcher rather than the manager so that real
        code path runs.
        """
        proxy = _dcr_proxy()
        cimd_url = "https://client.example/.well-known/mcp-client"
        mgr = CIMDClientManager()
        mgr._fetcher.fetch = AsyncMock(side_effect=CIMDFetchError("connection refused"))
        proxy._cimd_manager = mgr

        assert await proxy.get_client(cimd_url) is None

    async def test_decryption_error_on_stored_client_yields_none(self):
        """The DecryptionError guard still applies when CIMD is active."""
        proxy = _dcr_proxy()
        proxy._cimd_manager = CIMDClientManager()
        proxy._client_store = MagicMock()
        proxy._client_store.get = AsyncMock(side_effect=DecryptionError("bad key"))

        assert await proxy.get_client("https://client.example/mcp") is None


class TestCIMDDocumentValidation:
    """CIMD client-ID shape rules are enforced by FastMCP's CIMDClientManager."""

    def test_non_https_url_is_not_a_cimd_client_id(self):
        mgr = CIMDClientManager()
        assert mgr.is_cimd_client_id("http://client.example/mcp-client") is False
        assert mgr.is_cimd_client_id("https://client.example/.well-known/mcp-client") is True

    def test_root_path_url_is_not_a_cimd_client_id(self):
        mgr = CIMDClientManager()
        assert mgr.is_cimd_client_id("https://client.example/") is False
        assert mgr.is_cimd_client_id("https://client.example") is False

    def test_uuid_dcr_id_is_not_a_cimd_client_id(self):
        mgr = CIMDClientManager()
        assert mgr.is_cimd_client_id(str(uuid4())) is False


class TestCIMDRedirectValidation:
    def test_oidc_allowed_redirect_uris_restricts_cimd_redirects(self):
        """ProxyDCRClient.validate_redirect_uri applies the allowlist to CIMD clients too."""
        cimd_url = "https://client.example/.well-known/mcp-client"
        client = ProxyDCRClient(
            client_id=cimd_url,
            redirect_uris=None,
            cimd_document=CIMDDocument(
                client_id=cimd_url,
                redirect_uris=["https://client.example/callback"],
                token_endpoint_auth_method="none",
                grant_types=["authorization_code"],
            ),
            allowed_redirect_uri_patterns=["https://allowed.example/callback"],
        )
        with pytest.raises(InvalidRedirectUriError):
            client.validate_redirect_uri(AnyUrl("https://client.example/callback"))


class TestAuthServerMetadataCIMDAdvertisement:
    """The served authorization-server metadata must advertise CIMD support."""

    async def test_metadata_route_advertises_cimd(self, tmp_path):
        proxy = _real_proxy(tmp_path)
        app = Starlette(routes=proxy.get_routes(MCP_PATH))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://mcp.example") as client:
            response = await client.get(f"/.well-known/oauth-authorization-server{OAUTH_PREFIX}")

        assert response.status_code == 200
        metadata = response.json()
        assert metadata["client_id_metadata_document_supported"] is True
        assert "none" in metadata["token_endpoint_auth_methods_supported"]
        assert "private_key_jwt" in metadata["token_endpoint_auth_methods_supported"]
        assert metadata["registration_endpoint"] == f"https://mcp.example{OAUTH_PREFIX}/register"


# ---------------------------------------------------------------------------
# DCR hardening
# ---------------------------------------------------------------------------


class TestDCRRegistrationContractSnapshot:
    """Snapshot the DCR 201 response shape so a FastMCP upgrade that changes it fails CI."""

    async def test_registration_201_body_contains_expected_fields(self):
        """The 201 response must carry the fields MCP clients read back."""
        proxy = _dcr_proxy()
        handler = RegistrationHandler(provider=proxy, options=ClientRegistrationOptions(enabled=True))
        body = {
            "redirect_uris": ["http://127.0.0.1:33418/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "openid profile",
            "token_endpoint_auth_method": "none",
        }

        request = _dcr_request(body)
        response = await handler.handle(request)

        assert response.status_code == 201, f"Expected 201, got {response.status_code}"
        data = json.loads(bytes(response.body))
        # These are the fields MCP clients read from the registration response.
        for field in ("client_id", "redirect_uris", "grant_types", "scope", "token_endpoint_auth_method"):
            assert field in data, f"DCR 201 response missing field: {field!r}"
        # client_id must be UUID-shaped (our derived-id guarantee).
        UUID(data["client_id"])

    async def test_derived_id_inputs_are_stable(self):
        """The same five fields must always produce the same derived client_id.

        If FastMCP changes what register_client passes us, the id inputs change
        and every registered client must re-register.  This test pins the
        derivation inputs so a silent upstream change breaks CI.
        """
        proxy = _dcr_proxy(dcr_client_id_key="pinned-key-for-snapshot")
        body = {
            "redirect_uris": ["http://127.0.0.1:33418/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "openid profile",
            "token_endpoint_auth_method": "none",
        }

        handler = RegistrationHandler(provider=proxy, options=ClientRegistrationOptions(enabled=True))
        request = _dcr_request(body)
        response = await handler.handle(request)
        data = json.loads(bytes(response.body))
        # The exact UUID is computed from the HMAC of the sorted JSON of the five
        # fields.  Pin it here; a FastMCP change that alters the object passed to
        # register_client will produce a different UUID and fail this test.
        proxy2 = _dcr_proxy(dcr_client_id_key="pinned-key-for-snapshot")
        client_info = OAuthClientInformationFull(
            client_id="unused",
            redirect_uris=[AnyUrl("http://127.0.0.1:33418/callback")],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope="openid profile",
            token_endpoint_auth_method="none",
        )
        assert data["client_id"] == proxy2._derive_client_id(client_info)


class TestDCRNativeApplicationType:
    """The MCP client-registration spec says native clients send application_type: native.

    The field itself comes from OpenID Connect Dynamic Client Registration 1.0.
    """

    async def test_native_application_type_with_loopback_redirect_succeeds(self):
        """A DCR request carrying application_type='native' must be accepted.

        The MCP SDK and FastMCP do not reject this field but they strip it from
        the stored model (it is not in OAuthClientInformationFull).  The test
        verifies that registration still returns 201 and the client can be looked
        up by the derived id.
        """
        proxy = _dcr_proxy()
        handler = RegistrationHandler(provider=proxy, options=ClientRegistrationOptions(enabled=True))
        body = {
            "redirect_uris": ["http://127.0.0.1:9876/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "openid profile",
            "token_endpoint_auth_method": "none",
            "application_type": "native",
        }

        request = _dcr_request(body)
        response = await handler.handle(request)

        assert response.status_code == 201, f"native application_type should succeed; got {response.status_code}"
        data = json.loads(bytes(response.body))
        client_id = data["client_id"]
        # Must be retrievable from storage.
        stored = await proxy.get_client(client_id)
        assert stored is not None
        assert stored.client_id == client_id


# ---------------------------------------------------------------------------
# Microsoft Entra ID (AzureProvider) support
# ---------------------------------------------------------------------------

_ENTRA_TENANT = "11111111-2222-3333-4444-555555555555"
_ENTRA_CLIENT_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_ENTRA_OIDC = {
    **_OIDC,
    "oidc_issuer_url": f"https://login.microsoftonline.com/{_ENTRA_TENANT}/v2.0/.well-known/openid-configuration",
    "oidc_client_id": _ENTRA_CLIENT_ID,
    "oidc_audience": _ENTRA_CLIENT_ID,
    "oidc_required_scopes": [
        "openid",
        "profile",
        "offline_access",
        f"api://{_ENTRA_CLIENT_ID}/mcp-access",
    ],
}


def _real_entra_proxy(tmp_path: Path, **overrides: Any) -> KubecostEntraProvider:
    settings = _settings(**{**_ENTRA_OIDC, "oidc_storage_path": str(tmp_path), **overrides})
    with patch("mcp_kubecost.config.oidc.install_oauth_page_branding"):
        provider = create_oidc_provider(settings)
    assert isinstance(provider, KubecostEntraProvider)
    return provider


class TestParseEntraIssuer:
    @pytest.mark.parametrize(
        ("issuer_url", "expected"),
        [
            (
                f"https://login.microsoftonline.com/{_ENTRA_TENANT}/v2.0/.well-known/openid-configuration",
                ("login.microsoftonline.com", _ENTRA_TENANT),
            ),
            (
                f"https://login.microsoftonline.com/{_ENTRA_TENANT}/v2.0",
                ("login.microsoftonline.com", _ENTRA_TENANT),
            ),
            (
                "https://login.microsoftonline.com/organizations/v2.0/.well-known/openid-configuration",
                ("login.microsoftonline.com", "organizations"),
            ),
            (
                f"https://login.microsoftonline.us/{_ENTRA_TENANT}/v2.0/.well-known/openid-configuration",
                ("login.microsoftonline.us", _ENTRA_TENANT),
            ),
            (
                f"https://login.partner.microsoftonline.cn/{_ENTRA_TENANT}/v2.0/.well-known/openid-configuration",
                ("login.partner.microsoftonline.cn", _ENTRA_TENANT),
            ),
            (
                "https://keycloak.example.com/realms/kubecost/.well-known/openid-configuration",
                None,
            ),
            (
                "https://dev-12345.okta.com/.well-known/openid-configuration",
                None,
            ),
        ],
    )
    def test_detects_entra_authorities_and_extracts_tenant(
        self, issuer_url: str, expected: tuple[str, str] | None
    ) -> None:
        assert _parse_entra_issuer(issuer_url) == expected

    @pytest.mark.parametrize(
        "issuer_url",
        [
            "https://login.microsoftonline.com/.well-known/openid-configuration",
            "https://login.microsoftonline.com/v2.0/.well-known/openid-configuration",
            "https://login.microsoftonline.com/",
        ],
    )
    def test_rejects_entra_issuer_without_tenant(self, issuer_url: str) -> None:
        with pytest.raises(ConfigError, match="must include the tenant ID"):
            _parse_entra_issuer(issuer_url)


class TestParseEntraScopes:
    def test_splits_reporter_style_scopes_and_preserves_identifier_uri(self) -> None:
        custom, oidc, identifier_uri = _parse_entra_scopes(
            ["openid", "profile", "offline_access", f"api://{_ENTRA_CLIENT_ID}/mcp-access"],
            audience=_ENTRA_CLIENT_ID,
        )
        assert custom == ["mcp-access"]
        assert oidc == ["openid", "profile", "offline_access"]
        assert identifier_uri == f"api://{_ENTRA_CLIENT_ID}"

    def test_accepts_unprefixed_custom_scope(self) -> None:
        custom, oidc, identifier_uri = _parse_entra_scopes(["mcp-access"], audience=None)
        assert custom == ["mcp-access"]
        assert oidc == []
        assert identifier_uri is None

    def test_preserves_custom_application_id_uri_from_scope(self) -> None:
        custom, oidc, identifier_uri = _parse_entra_scopes(
            ["openid", "api://kubecost-mcp/read", "api://kubecost-mcp/write"],
            audience=None,
        )
        assert custom == ["read", "write"]
        assert oidc == ["openid"]
        assert identifier_uri == "api://kubecost-mcp"

    def test_uses_uri_audience_as_identifier_uri_for_unprefixed_scopes(self) -> None:
        custom, oidc, identifier_uri = _parse_entra_scopes(
            ["mcp-access"],
            audience="api://kubecost-mcp/",
        )
        assert custom == ["mcp-access"]
        assert oidc == []
        assert identifier_uri == "api://kubecost-mcp"

    def test_rejects_oidc_only_scopes(self) -> None:
        with pytest.raises(ConfigError, match="at least one custom API scope"):
            _parse_entra_scopes(["openid", "profile", "offline_access"], audience=None)

    def test_rejects_multiple_identifier_uris(self) -> None:
        with pytest.raises(ConfigError, match="multiple Application ID URIs"):
            _parse_entra_scopes(["api://app-a/read", "api://app-b/write"], audience=None)

    @pytest.mark.parametrize("bad_scope", ["api://cid/", "foo/bar"])
    def test_rejects_malformed_scope(self, bad_scope: str) -> None:
        with pytest.raises(ConfigError, match="Invalid Microsoft Entra ID scope"):
            _parse_entra_scopes([bad_scope], audience=None)


class TestKubecostEntraProvider:
    def test_kwargs_still_exist_on_azure_provider(self) -> None:
        sig = inspect.signature(AzureProvider.__init__)
        for kwarg in (
            "client_id",
            "client_secret",
            "tenant_id",
            "base_authority",
            "identifier_uri",
            "required_scopes",
            "additional_authorize_scopes",
            "base_url",
            "resource_base_url",
            "redirect_path",
            "allowed_client_redirect_uris",
            "client_storage",
            "jwt_signing_key",
            "require_authorization_consent",
        ):
            assert kwarg in sig.parameters, f"AzureProvider.__init__ no longer accepts {kwarg!r}"
        assert KubecostEntraProvider.get_client is not AzureProvider.get_client

    async def test_authorize_drops_resource_and_prefixes_upstream_scopes(self, tmp_path: Path) -> None:
        provider = _real_entra_proxy(tmp_path)
        client = OAuthClientInformationFull(
            client_id="mcp-client-1",
            redirect_uris=[AnyUrl("http://127.0.0.1:54321/callback")],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope="mcp-access",
            token_endpoint_auth_method="none",
        )
        await provider.register_client(client)

        params = AuthorizationParams(
            state="client-state",
            scopes=["mcp-access"],
            code_challenge="challenge-value",
            redirect_uri=AnyUrl("http://127.0.0.1:54321/callback"),
            redirect_uri_provided_explicitly=True,
            resource="https://mcp.example/mcp",
        )
        redirect_url = await provider.authorize(client, params)
        txn_id = parse_qs(urlparse(redirect_url).query)["txn_id"][0]
        txn = await provider._transaction_store.get(key=txn_id)
        assert txn is not None
        assert txn.resource is None

        upstream_url = provider._build_upstream_authorize_url(txn_id, txn.model_dump())
        upstream_query = parse_qs(urlparse(upstream_url).query)
        assert "resource" not in upstream_query
        upstream_scopes = upstream_query["scope"][0].split()
        assert f"api://{_ENTRA_CLIENT_ID}/mcp-access" in upstream_scopes
        assert "openid" in upstream_scopes
        assert "profile" in upstream_scopes
        assert "offline_access" in upstream_scopes

    def test_token_validator_requires_short_scope_and_accepts_client_id_or_identifier_uri(self, tmp_path: Path) -> None:
        provider = _real_entra_proxy(tmp_path)
        verifier = provider._token_validator
        assert isinstance(verifier, JWTVerifier)
        assert verifier.required_scopes == ["mcp-access"]
        assert verifier.audience == [_ENTRA_CLIENT_ID, f"api://{_ENTRA_CLIENT_ID}"]
        assert verifier.issuer == f"https://login.microsoftonline.com/{_ENTRA_TENANT}/v2.0"

    def test_custom_identifier_uri_propagates_to_verifier_and_scope_prefixing(self, tmp_path: Path) -> None:
        provider = _real_entra_proxy(
            tmp_path,
            oidc_audience=None,
            oidc_required_scopes=["openid", "api://kubecost-mcp/mcp-access"],
        )
        assert provider.identifier_uri == "api://kubecost-mcp"
        verifier = provider._token_validator
        assert isinstance(verifier, JWTVerifier)
        assert verifier.required_scopes == ["mcp-access"]
        assert verifier.audience == [_ENTRA_CLIENT_ID, "api://kubecost-mcp"]
        assert provider._prepare_scopes_for_token_exchange(["mcp-access"]) == [
            "api://kubecost-mcp/mcp-access",
            "openid",
            "offline_access",
        ]
        assert provider._translate_scopes_from_idp(["api://kubecost-mcp/mcp-access", "openid"]) == [
            "mcp-access",
            "openid",
        ]

    @pytest.mark.parametrize(
        ("tenant", "warnings"),
        [("common", 1), ("organizations", 1), ("consumers", 1), ("Common", 1), (_ENTRA_TENANT, 0)],
    )
    def test_warns_once_when_the_authority_is_multi_tenant(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, tenant: str, warnings: int
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="mcp_kubecost.config.oidc"):
            _real_entra_proxy(tmp_path, oidc_issuer_url=f"https://login.microsoftonline.com/{tenant}/v2.0")
        assert caplog.text.count("multi-tenant Entra authority") == warnings

    def test_warns_only_on_unmatched_audience(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="mcp_kubecost.config.oidc"):
            _real_entra_proxy(tmp_path, oidc_audience=_ENTRA_CLIENT_ID)
        assert "OIDC_AUDIENCE" not in caplog.text

        with caplog.at_level(logging.WARNING, logger="mcp_kubecost.config.oidc"):
            _real_entra_proxy(tmp_path / "other", oidc_audience="some-other-audience")
        assert "OIDC_AUDIENCE" in caplog.text

    def test_no_warning_when_trailing_slash_audience_becomes_identifier_uri(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="mcp_kubecost.config.oidc"):
            provider = _real_entra_proxy(
                tmp_path,
                oidc_audience="api://kubecost-mcp/",
                oidc_required_scopes=["mcp-access"],
            )
        assert provider.identifier_uri == "api://kubecost-mcp"
        assert "OIDC_AUDIENCE" not in caplog.text

    async def test_mixin_routes_metadata_and_idempotent_dcr_work_on_entra_provider(self, tmp_path: Path) -> None:
        provider = _real_entra_proxy(tmp_path)
        routes = provider.get_routes(MCP_PATH)
        paths = {route.path for route in routes}
        assert "/oauth/mcp/authorize" in paths
        assert "/oauth/mcp/callback" in paths
        assert "/oauth/mcp/register" in paths
        assert "/.well-known/oauth-authorization-server/oauth/mcp" in paths
        assert "/.well-known/oauth-authorization-server" in paths
        assert "/.well-known/oauth-protected-resource/mcp" in paths
        assert "/.well-known/oauth-protected-resource" in paths

        app = Starlette(routes=routes)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://mcp.example") as client:
            response = await client.get(f"/.well-known/oauth-authorization-server{OAUTH_PREFIX}")
        assert response.status_code == 200
        metadata = response.json()
        assert metadata["scopes_supported"] == ["mcp-access"]
        assert metadata["client_id_metadata_document_supported"] is True

        # Idempotent DCR from KubecostProxyMixin
        body = {
            "redirect_uris": ["http://127.0.0.1:41234/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "mcp-access",
            "token_endpoint_auth_method": "none",
        }
        handler = RegistrationHandler(provider=provider, options=ClientRegistrationOptions(enabled=True))
        first = json.loads(bytes((await handler.handle(_dcr_request(body))).body))
        second = json.loads(bytes((await handler.handle(_dcr_request(body))).body))
        assert first["client_id"] == second["client_id"]
        UUID(first["client_id"])

    async def test_decryption_error_guard_applies_to_entra_provider(self, tmp_path: Path) -> None:
        provider = _real_entra_proxy(tmp_path)
        provider._client_store = MagicMock()
        provider._client_store.get = AsyncMock(side_effect=DecryptionError("bad key"))
        assert await provider.get_client("some-client-id") is None
