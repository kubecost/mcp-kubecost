"""OIDC authentication provider factory.

Builds a FastMCP ``OIDCProxy`` (or ``AzureProvider`` when ``OIDC_ISSUER_URL``
points to Microsoft Entra ID) from environment-backed settings when
``AUTH_MODE=oidc``. Returns ``None`` when OIDC is not enabled, letting
the server start without auth on the MCP endpoint.

Access-token format is detected from the IdP token response: JWT access
tokens are verified as-is; opaque tokens fall back to the
``id_token``. There is no user-facing override.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import shutil
import ssl
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.server.auth.oauth_proxy.models import UpstreamTokenSet
from fastmcp.server.auth.oidc_proxy import OIDCProxy
from fastmcp.server.auth.providers.azure import OIDC_SCOPES as ENTRA_OIDC_SCOPES, AzureProvider
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.utilities.auth import decode_jwt_header
from key_value.aio.errors.wrappers import DecryptionError
from key_value.aio.stores.filetree import (
    FileTreeStore,
    FileTreeV1CollectionSanitizationStrategy,
    FileTreeV1KeySanitizationStrategy,
)
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from mcp.server.auth.provider import AccessToken as SdkAccessToken, AuthorizationCode, RefreshToken
from mcp.shared.auth import OAuthClientInformationFull
from starlette.routing import Route

from mcp_kubecost.branding import install_oauth_page_branding
from mcp_kubecost.config.settings import AuthMode, Settings, get_settings
from mcp_kubecost.errors import ConfigError

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
OAUTH_PREFIX = "/oauth/mcp"
OAUTH_CALLBACK_PATH = "/callback"
_AUTHORIZATION_SERVER_METADATA_PATH = "/.well-known/oauth-authorization-server"
_OIDC_METADATA_PATH = "/.well-known/openid-configuration"
_PROTECTED_RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource"

# Microsoft Entra ID authority hosts recognized for automatic AzureProvider selection.
_ENTRA_AUTHORITIES = frozenset(
    {
        "login.microsoftonline.com",
        "login.microsoftonline.us",
        "login.partner.microsoftonline.cn",
    }
)

# Path segments that cannot be an Entra tenant ID (GUID, domain, or multi-tenant keyword).
_ENTRA_NON_TENANT_SEGMENTS = frozenset({".well-known", "v2.0", "discovery", "oauth2"})

# Entra authorities that sign in accounts from outside any one tenant.
_ENTRA_MULTI_TENANT_SEGMENTS = frozenset({"common", "organizations", "consumers"})

# Per-request: True when the current verification token is the OIDC id_token.
_verify_id_token: ContextVar[bool] = ContextVar("oidc_verify_id_token", default=False)


def _parse_entra_issuer(issuer_url: str) -> tuple[str, str] | None:
    """Return ``(base_authority, tenant_id)`` when ``issuer_url`` is Microsoft Entra ID.

    Returns ``None`` for non-Entra issuers. Raises ``ConfigError`` when the host is an
    Entra authority but no tenant segment is present in the path.
    """
    parsed = urlparse(issuer_url)
    host = (parsed.hostname or "").lower()
    if host not in _ENTRA_AUTHORITIES:
        return None

    segments = [segment for segment in parsed.path.split("/") if segment]
    if not segments or segments[0].lower() in _ENTRA_NON_TENANT_SEGMENTS:
        raise ConfigError(
            f"Microsoft Entra ID OIDC_ISSUER_URL ({issuer_url!r}) must include the tenant ID "
            f"(for example: https://{host}/<tenant-id>/v2.0/.well-known/openid-configuration)"
        )
    return host, segments[0]


def _warn_if_multi_tenant(tenant_id: str) -> None:
    """Warn when the issuer admits accounts from outside one tenant; nothing here narrows them."""
    if tenant_id.lower() in _ENTRA_MULTI_TENANT_SEGMENTS:
        logger.warning(
            "OIDC_ISSUER_URL uses the multi-tenant Entra authority %r: any account it covers can sign in "
            "and call every tool. To restrict access, use a single-tenant issuer (your tenant ID) and set "
            "'Assignment required' on the enterprise application.",
            tenant_id,
        )


def _parse_entra_scopes(
    scopes: list[str],
    *,
    audience: str | None,
) -> tuple[list[str], list[str], str | None]:
    """Split ``OIDC_REQUIRED_SCOPES`` into Entra custom scopes, OIDC scopes, and identifier URI.

    Entra v2.0 requires custom API scopes to be prefixed with the app's Application ID URI
    (e.g. ``api://<client-id>/mcp-access``) on outbound requests, while its access tokens
    carry only the short scope name (``mcp-access``) in the ``scp`` claim and never include
    standard OIDC scopes (``openid``, ``profile``, ``email``, ``offline_access``).

    Returns ``(custom_short_scopes, oidc_scopes, identifier_uri)``.
    """
    oidc_scopes: list[str] = []
    custom_scopes: list[str] = []
    discovered_uris: list[str] = []

    for scope in scopes:
        if scope in ENTRA_OIDC_SCOPES:
            oidc_scopes.append(scope)
            continue
        if "://" in scope:
            uri, _, short_name = scope.rpartition("/")
            if not short_name or "://" not in uri:
                raise ConfigError(
                    f"Invalid Microsoft Entra ID scope {scope!r}: expected '<identifier-uri>/<scope-name>' "
                    "or an unprefixed scope name such as 'mcp-access'"
                )
            discovered_uris.append(uri)
            custom_scopes.append(short_name)
        elif "/" in scope:
            raise ConfigError(
                f"Invalid Microsoft Entra ID scope {scope!r}: expected '<identifier-uri>/<scope-name>' "
                "or an unprefixed scope name such as 'mcp-access'"
            )
        else:
            custom_scopes.append(scope)

    unique_uris = list(dict.fromkeys(discovered_uris))
    if len(unique_uris) > 1:
        raise ConfigError(
            "Microsoft Entra ID allows only one API resource per access token, but "
            f"OIDC_REQUIRED_SCOPES references multiple Application ID URIs: {', '.join(unique_uris)}"
        )

    unique_custom_scopes = list(dict.fromkeys(custom_scopes))
    if not unique_custom_scopes:
        raise ConfigError(
            "Microsoft Entra ID requires at least one custom API scope in OIDC_REQUIRED_SCOPES "
            "(for example, 'mcp-access' or 'api://<client-id>/mcp-access'). Standard OIDC scopes "
            "(openid, profile, email, offline_access) are not included in Entra access token 'scp' claims."
        )

    identifier_uri: str | None = unique_uris[0] if unique_uris else None
    if identifier_uri is None and audience and "://" in audience:
        identifier_uri = audience.rstrip("/")

    return unique_custom_scopes, list(dict.fromkeys(oidc_scopes)), identifier_uri


def looks_like_jwt(token: str) -> bool:
    """Return True when ``token`` is a three-part JWT with a JSON ``alg`` header."""
    if not token or token.count(".") != 2:
        return False
    try:
        header = decode_jwt_header(token)
    except (ValueError, KeyError, IndexError, json.JSONDecodeError, UnicodeDecodeError):
        return False
    return isinstance(header, dict) and "alg" in header


class AdaptiveTokenVerifier(TokenVerifier):
    """Route verification to the access-token or id_token JWTVerifier."""

    def __init__(self, access_verifier: TokenVerifier, id_token_verifier: TokenVerifier) -> None:
        super().__init__(required_scopes=access_verifier.required_scopes)
        self._access_verifier = access_verifier
        self._id_token_verifier = id_token_verifier

    async def verify_token(self, token: str) -> AccessToken | None:
        if _verify_id_token.get():
            return await self._id_token_verifier.verify_token(token)
        return await self._access_verifier.verify_token(token)


class KubecostProxyMixin(OAuthProxy):
    """Shared ``OAuthProxy`` overrides for all Kubecost OAuth/OIDC providers.

    Provides:
    - Fixed ``/oauth/mcp`` operational routes and root ``/.well-known/*`` aliases
    - Deterministic HMAC-derived Dynamic Client Registration IDs
    - ``DecryptionError`` guards on stored OAuth state after key rotation
    - Operator-visible warnings when an authorization code is rejected
    """

    def __init__(
        self,
        *,
        dcr_client_id_key: str,
        storage_dir: Path,
        state_store: FileTreeStore,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._dcr_client_id_key: bytes = dcr_client_id_key.encode()
        self._storage_dir = storage_dir
        # The unwrapped store under ``client_storage``; the server culls it (see oauth_state).
        self.state_store = state_store

    def _derive_client_id(self, client_info: OAuthClientInformationFull) -> str:
        """Return a stable client_id for a registration: same metadata, same id.

        The MCP SDK mints a fresh ``uuid4()`` per ``/register`` call with no
        dedupe. A client that opens two connections at once therefore ends up
        with two identities sharing one loopback callback port, and the
        authorization code minted for one is redeemed by the other — which
        FastMCP rejects as a client ID mismatch, leaving the browser showing
        success while the session never establishes.

        Keyed on the storage encryption key so ids are not guessable across
        deployments. When that key is ephemeral the storage is wiped at startup
        anyway, so ids have no need to survive the restart.
        """
        material = json.dumps(
            {
                "redirect_uris": sorted(str(uri) for uri in client_info.redirect_uris or []),
                "client_name": client_info.client_name or "",
                "grant_types": sorted(client_info.grant_types or []),
                "response_types": sorted(client_info.response_types or []),
                "scope": client_info.scope or "",
                "token_endpoint_auth_method": client_info.token_endpoint_auth_method or "",
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        digest = hmac.new(self._dcr_client_id_key, material.encode(), hashlib.sha256).hexdigest()
        # UUID shape keeps the wire format identical to the SDK's uuid4().
        return str(uuid.UUID(digest[:32]))

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        """Mount OAuth routes at the fixed public namespace.

        FastMCP uses ``base_url`` to advertise path-prefixed endpoints but
        normally mounts the operational routes at the application root. Mount
        them at the same paths we advertise so Kubernetes routing never needs
        to rewrite requests. Discovery stays in the RFC-defined well-known
        namespace, plus root-level aliases for clients that never read the
        advertised URL — see ``_metadata_routes``.
        """
        if mcp_path not in (None, MCP_PATH):
            raise ConfigError(f"The MCP endpoint is fixed at {MCP_PATH}; received {mcp_path!r}")

        mounted: list[Route] = []
        for route in super().get_routes(MCP_PATH):
            if route.path.startswith("/.well-known/"):
                mounted.extend(self._metadata_routes(route))
            else:
                mounted.append(self._copy_route(route, f"{OAUTH_PREFIX}{route.path}"))
        return mounted

    def _metadata_routes(self, route: Route) -> list[Route]:
        """Return every path one discovery document is served from.

        The path-suffixed URLs are the spec-correct ones and the only ones this
        server advertises: RFC 8414 §3.1 for the authorization server (issuer
        ``/oauth/mcp``) and RFC 9728 §3.1 for the protected resource (``/mcp``).

        The bare root paths are aliases for a client that never learns those
        URLs — one that drops the ``WWW-Authenticate: resource_metadata=...``
        hint from the 401, for instance a browser reading a cross-origin
        response, or an MCP proxy that does not relay the header. Such a client
        probes the origin root, and on a 404 the MCP SDKs fall back to *default*
        endpoints (``/authorize``, ``/token``, ``/register``) that this server
        does not mount, so the flow dead-ends on a 404 at ``/authorize`` with no
        hint of the real prefix. Answering at the root ends that chain one step
        earlier, with the correct endpoints.
        """
        if route.path == _AUTHORIZATION_SERVER_METADATA_PATH:
            return [
                self._copy_route(route, f"{_AUTHORIZATION_SERVER_METADATA_PATH}{OAUTH_PREFIX}"),
                self._copy_route(route, f"{_OIDC_METADATA_PATH}{OAUTH_PREFIX}"),
                route,
                self._copy_route(route, _OIDC_METADATA_PATH),
            ]
        if route.path == f"{_PROTECTED_RESOURCE_METADATA_PATH}{MCP_PATH}":
            return [route, self._copy_route(route, _PROTECTED_RESOURCE_METADATA_PATH)]
        return [route]

    @staticmethod
    def _copy_route(route: Route, path: str) -> Route:
        """Copy a Starlette route while changing only its mounted path."""
        return Route(
            path=path,
            endpoint=route.endpoint,
            methods=route.methods,
            name=route.name,
            include_in_schema=route.include_in_schema,
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """Register a client under an id derived from its metadata.

        Mutated in place because ``RegistrationHandler`` returns this same
        object as the 201 body, so the client sees the derived id too.
        Delegates to ``super()`` rather than short-circuiting on an existing
        entry, keeping redirect-URI validation on every registration.
        """
        client_info.client_id = self._derive_client_id(client_info)
        await super().register_client(client_info)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        """Wrap the parent with a DecryptionError guard.

        A key rotation (new OIDC_STORAGE_ENCRYPTION_KEY without wiping the storage
        directory) leaves ciphertext on disk that cannot be decrypted with the current
        key. Without this guard the error propagates as an unhandled exception inside
        FastMCP's request handlers. Returning None lets FastMCP respond with a clean
        401 instead of a 500 traceback.
        """
        try:
            client = await super().get_client(client_id)
        except DecryptionError:
            logger.error(
                "Failed to decrypt stored OAuth client %r — the storage was likely written "
                "with a different OIDC_STORAGE_ENCRYPTION_KEY. "
                "Set OIDC_STORAGE_ENCRYPTION_KEY to the original key, or clear the "
                "OIDC storage directory (%s) and restart so clients re-register.",
                client_id,
                self._storage_dir,
            )
            return None
        return client

    async def load_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: str,
    ) -> AuthorizationCode | None:
        """Reject codes as FastMCP does, but say so at a level operators see.

        FastMCP logs the specific reason at DEBUG, so in production this failure
        otherwise reaches the operator as a bare 401 with no explanation.
        Also catches DecryptionError when the storage key has rotated.
        """
        try:
            result = await super().load_authorization_code(client, authorization_code)
        except DecryptionError:
            logger.error(
                "Failed to decrypt authorization code for client %s — the storage was likely "
                "written with a different OIDC_STORAGE_ENCRYPTION_KEY. "
                "Set OIDC_STORAGE_ENCRYPTION_KEY to the original key, or clear the "
                "OIDC storage directory and restart so clients re-register.",
                client.client_id,
            )
            return None
        if result is None:
            logger.warning(
                "Rejected authorization code for client %s — the code was not found, has "
                "expired, or was issued to a different client_id. Enable DEBUG logging on "
                "fastmcp.server.auth for the specific reason.",
                client.client_id,
            )
        return result

    async def load_access_token(self, token: str) -> SdkAccessToken | None:
        """Wrap the parent with a DecryptionError guard."""
        try:
            return await super().load_access_token(token)
        except DecryptionError:
            logger.error(
                "Failed to decrypt stored access token — the storage was likely written "
                "with a different OIDC_STORAGE_ENCRYPTION_KEY. "
                "Clients will need to re-authenticate."
            )
            return None

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        """Wrap the parent with a DecryptionError guard."""
        try:
            return await super().load_refresh_token(client, refresh_token)
        except DecryptionError:
            logger.error(
                "Failed to decrypt stored refresh token for client %s — the storage was likely "
                "written with a different OIDC_STORAGE_ENCRYPTION_KEY. "
                "Clients will need to re-authenticate.",
                client.client_id,
            )
            return None


class AdaptiveOidcProxy(KubecostProxyMixin, OIDCProxy):
    """OIDC proxy that verifies JWT access tokens, else the OIDC id_token.

    Inherits fixed routes, idempotent DCR, and ``DecryptionError`` guards from
    ``KubecostProxyMixin``.
    """

    def __init__(
        self,
        *,
        dcr_client_id_key: str,
        storage_dir: Path,
        state_store: FileTreeStore,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            dcr_client_id_key=dcr_client_id_key, storage_dir=storage_dir, state_store=state_store, **kwargs
        )
        self._logged_opaque: bool = False
        self._install_adaptive_verifier()

    def _install_adaptive_verifier(self) -> None:
        """Wrap FastMCP's access-token JWTVerifier with an id_token fallback."""
        access_verifier = self._token_validator
        id_token_verifier = JWTVerifier(
            jwks_uri=str(self.oidc_config.jwks_uri),
            issuer=str(self.oidc_config.issuer),
            audience=self._upstream_client_id,
            required_scopes=None,
        )
        self._token_validator = AdaptiveTokenVerifier(access_verifier, id_token_verifier)

    def _get_verification_token(self, upstream_token_set: UpstreamTokenSet) -> str | None:
        access_token = upstream_token_set.access_token
        if looks_like_jwt(access_token):
            _verify_id_token.set(False)
            return access_token

        _verify_id_token.set(True)
        if not self._logged_opaque:
            logger.info("OIDC access token is not a JWT; verifying id_token instead")
            self._logged_opaque = True

        id_token = upstream_token_set.raw_token_data.get("id_token")
        if id_token is None:
            logger.warning("OIDC access token is opaque but no id_token was in the token response")
        return id_token

    def _uses_alternate_verification(self) -> bool:
        return _verify_id_token.get()


class KubecostEntraProvider(KubecostProxyMixin, AzureProvider):
    """Microsoft Entra ID provider with Kubecost's fixed routes, DCR, and storage guards.

    Delegates Entra-specific OAuth behavior (dropping RFC 8707 ``resource``, prefixing
    custom API scopes with ``identifier_uri``, validating short-form ``scp`` claims,
    and sending scopes during token exchange and refresh) to FastMCP's ``AzureProvider``.
    """


_TLS_HINT = (
    "The TLS handshake with OIDC_ISSUER_URL failed certificate verification, so nothing was "
    "fetched. The issuer's chain is not anchored in this container's trust store: either the "
    "store is empty, or the issuer (or an intercepting egress proxy) is signed by a private CA. "
    "Mount that CA into /etc/pki/ca-trust/source/anchors, or point SSL_CERT_FILE at a PEM bundle "
    "that includes it."
)

_CONNECT_HINT = (
    "The connection to OIDC_ISSUER_URL never completed, so nothing was fetched. Check that the "
    "host resolves and that this pod's egress — NetworkPolicy, proxy, firewall — permits it."
)

_METADATA_HINT = (
    "Most often this means OIDC_ISSUER_URL returned an HTML login page instead of "
    "JSON discovery metadata. Confirm that MCP_EXTERNAL_URL names the public origin "
    "and that the reverse proxy routes /mcp, /oauth/mcp, and their well-known metadata "
    "paths to this Service without rewriting them."
)


def _startup_failure_hint(exc: BaseException) -> str:
    """Return the remediation hint matching how discovery actually failed.

    The default hint describes a reachable endpoint serving the wrong body. A
    transport failure never got that far, so naming reverse-proxy rewriting
    there sends the reader somewhere the bytes never reached.
    """
    chain: list[BaseException] = []
    seen: set[int] = set()
    cursor: BaseException | None = exc
    while cursor is not None and id(cursor) not in seen:
        seen.add(id(cursor))
        chain.append(cursor)
        cursor = cursor.__cause__ or cursor.__context__

    if any(isinstance(link, ssl.SSLError) for link in chain):
        return _TLS_HINT
    # httpx/httpx2 transport errors do not subclass OSError, so match the
    # underlying socket failure or the exception name FastMCP surfaces.
    if any(isinstance(link, OSError) or type(link).__name__ in {"ConnectError", "ConnectTimeout"} for link in chain):
        return _CONNECT_HINT
    return _METADATA_HINT


def create_oidc_provider(settings: Settings | None = None) -> OAuthProxy | None:
    """Return a configured OAuth/OIDC proxy if OIDC is enabled, else ``None``.

    Automatically selects ``KubecostEntraProvider`` (backed by FastMCP's
    ``AzureProvider``) when ``OIDC_ISSUER_URL`` targets Microsoft Entra ID, and
    ``AdaptiveOidcProxy`` (backed by ``OIDCProxy``) for all other OIDC providers.

    Parameters
    ----------
    settings:
        Explicit settings instance; defaults to ``get_settings()`` when omitted.

    Returns
    -------
    OAuthProxy | None
        The provider to pass as ``auth=`` to ``FastMCP()``, or ``None`` to
        leave the endpoint unauthenticated.
    """
    if settings is None:
        settings = get_settings()

    if settings.auth_mode != AuthMode.OIDC:
        return None

    # Restyle FastMCP's consent and OAuth error pages as Kubecost. Only reachable
    # under OIDC — the other auth modes serve no browser-facing OAuth pages — so
    # it is installed here rather than at import time.
    install_oauth_page_branding()

    # These are guaranteed non-None by Settings — either an explicit value was supplied
    # or a secure key was auto-generated at startup.
    assert settings.oidc_issuer_url is not None
    assert settings.oidc_client_id is not None
    assert settings.oidc_client_secret is not None
    assert settings.external_url is not None
    assert settings.oidc_jwt_signing_key is not None
    assert settings.oidc_storage_encryption_key is not None

    entra_target = _parse_entra_issuer(settings.oidc_issuer_url)
    logger.info(
        "OIDC enabled — provider=%s, entra=%s, external_url=%s, mcp_path=%s, oauth_prefix=%s",
        settings.oidc_issuer_url,
        entra_target is not None,
        settings.external_url,
        MCP_PATH,
        OAUTH_PREFIX,
    )
    logger.info("CIMD enabled — metadata validation and SSRF protection provided by FastMCP")

    try:
        storage_dir = Path(settings.oidc_storage_path)
        # oidc_ephemeral_keys means the storage encryption key was auto-generated this
        # startup, so anything already on disk was encrypted with a key we no longer
        # have and every read would fail. Discard it rather than serve errors. An
        # auto-generated *signing* key does not land here — see get_settings().
        # _get_oidc_storage_path() guarantees this is a nested path, never '/' or '/var'.
        if settings.oidc_ephemeral_keys:
            shutil.rmtree(storage_dir, ignore_errors=True)
        storage_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        file_store = FileTreeStore(
            data_directory=storage_dir,
            key_sanitization_strategy=FileTreeV1KeySanitizationStrategy(storage_dir),
            collection_sanitization_strategy=FileTreeV1CollectionSanitizationStrategy(storage_dir),
        )
        encrypted_storage = FernetEncryptionWrapper(
            file_store,
            fernet=Fernet(settings.oidc_storage_encryption_key.encode()),
        )
        if entra_target is not None:
            base_authority, tenant_id = entra_target
            _warn_if_multi_tenant(tenant_id)
            required_scopes, oidc_scopes, identifier_uri = _parse_entra_scopes(
                settings.oidc_required_scopes,
                audience=settings.oidc_audience,
            )
            effective_identifier_uri = identifier_uri or f"api://{settings.oidc_client_id}"
            # _parse_entra_scopes strips a trailing slash before adopting a URI audience as
            # identifier_uri, so compare the same normalized form here.
            normalized_audience = settings.oidc_audience.rstrip("/") if settings.oidc_audience else None
            if normalized_audience and normalized_audience not in (
                settings.oidc_client_id,
                effective_identifier_uri,
            ):
                logger.warning(
                    "OIDC_AUDIENCE=%r is ignored for Microsoft Entra ID; tokens are validated "
                    "against client_id (%s) and identifier_uri (%s).",
                    settings.oidc_audience,
                    settings.oidc_client_id,
                    effective_identifier_uri,
                )
            return KubecostEntraProvider(
                client_id=settings.oidc_client_id,
                client_secret=settings.oidc_client_secret,
                tenant_id=tenant_id,
                base_authority=base_authority,
                identifier_uri=identifier_uri,
                required_scopes=required_scopes,
                additional_authorize_scopes=oidc_scopes or None,
                base_url=f"{settings.external_url}{OAUTH_PREFIX}",
                resource_base_url=settings.external_url,
                redirect_path=OAUTH_CALLBACK_PATH,
                allowed_client_redirect_uris=settings.oidc_allowed_client_redirect_uris,
                client_storage=encrypted_storage,
                jwt_signing_key=settings.oidc_jwt_signing_key,
                require_authorization_consent="remember",
                dcr_client_id_key=settings.oidc_storage_encryption_key,
                storage_dir=storage_dir,
                state_store=file_store,
            )
        return AdaptiveOidcProxy(
            config_url=settings.oidc_issuer_url,
            client_id=settings.oidc_client_id,
            client_secret=settings.oidc_client_secret,
            audience=settings.oidc_audience,
            base_url=f"{settings.external_url}{OAUTH_PREFIX}",
            resource_base_url=settings.external_url,
            redirect_path=OAUTH_CALLBACK_PATH,
            required_scopes=settings.oidc_required_scopes or None,
            allowed_client_redirect_uris=settings.oidc_allowed_client_redirect_uris,
            client_storage=encrypted_storage,
            jwt_signing_key=settings.oidc_jwt_signing_key,
            require_authorization_consent="remember",
            dcr_client_id_key=settings.oidc_storage_encryption_key,
            storage_dir=storage_dir,
            state_store=file_store,
        )
    except ConfigError:
        raise
    except Exception as exc:
        logger.debug("OIDC provider initialization failed", exc_info=True)
        raise ConfigError(
            f"OIDC provider initialization failed ({type(exc).__name__}): {exc}. {_startup_failure_hint(exc)}"
        ) from exc
