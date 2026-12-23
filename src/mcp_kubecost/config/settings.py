"""Environment-backed runtime settings."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import secrets
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from urllib.parse import urlparse

from cryptography.fernet import Fernet

from mcp_kubecost.errors import ConfigError

logger = logging.getLogger(__name__)


class AuthMode(Enum):
    """Supported authentication modes for the HTTP transport."""

    NONE = "none"
    OPEN = "open"  # Explicit no-auth: unlike none, no startup warning on a non-loopback bind
    OIDC = "oidc"
    API_KEY = "api_key"


_HTTP_TRANSPORTS = frozenset({"http", "sse", "streamable-http"})


@dataclass(frozen=True)
class Settings:
    """Runtime settings used by transport and tool layers."""

    # ``None`` when this process is embedded in a host application that installs
    # its own transport via ``client.set_http_backend`` — the host owns the URL
    # and credentials, so there is nothing for this server to dial. Standalone
    # runs still require it; ``create_server`` enforces that at startup.
    kubecost_base_url: str | None
    kubecost_api_base_path: str
    KUBECOST_API_KEY: str | None
    require_client_api_key: bool
    ssl_verify: bool | str  # resolved by client._resolve_verify(); True means the OS trust store
    request_timeout_seconds: float
    retry_count: int
    default_window: str
    enable_view_id_support: bool
    log_level: str
    rate_limit_requests_per_second: float
    rate_limit_burst_capacity: int
    max_concurrent_tool_calls: int

    # OIDC authentication (HTTP transport only)
    auth_mode: AuthMode
    oidc_issuer_url: str | None
    oidc_client_id: str | None
    oidc_client_secret: str | None
    oidc_audience: str | None
    external_url: str | None
    oidc_required_scopes: list[str]
    oidc_allowed_client_redirect_uris: list[str] | None
    oidc_storage_path: str
    oidc_jwt_signing_key: str | None
    oidc_storage_encryption_key: str | None
    oidc_ephemeral_keys: bool
    tool_call_timeout_seconds: float = 600.0

    def to_loggable_dict(self) -> dict:
        """Return a copy of settings safe for logging (sensitive fields redacted)."""
        d = dataclasses.asdict(self)
        # Key must match the dataclass field name exactly (dataclasses.asdict uses field names).
        # The field is intentionally uppercase (KUBECOST_API_KEY) — do not rename without updating here.
        if d.get("KUBECOST_API_KEY") is not None:
            d["KUBECOST_API_KEY"] = "***"
        for name in (
            "oidc_client_secret",
            "oidc_jwt_signing_key",
            "oidc_storage_encryption_key",
        ):
            if d.get(name) is not None:
                d[name] = "***"
        # These are validated only in oidc mode, so in another mode they can still hold credentials.
        for name in ("oidc_issuer_url", "external_url"):
            if "@" in (d.get(name) or ""):
                d[name] = "***"
        # Serialize auth_mode as its string value for readability
        d["auth_mode"] = self.auth_mode.value
        return d


def is_http_mode(argv: Sequence[str] | None = None) -> bool:
    """Return True when this process is (or will be) serving Streamable HTTP.

    FastMCP's CLI applies ``transport`` from ``config/fastmcp-http.json`` only when it
    calls ``run_async``, so ``fastmcp.settings.transport`` is still ``stdio``
    while ``server.py`` is imported. Detect HTTP from ``FASTMCP_TRANSPORT`` or
    the CLI argv instead.
    """
    transport = os.getenv("FASTMCP_TRANSPORT", "").strip().lower()
    if transport in _HTTP_TRANSPORTS:
        return True
    args = list(sys.argv if argv is None else argv)
    if any("fastmcp-http.json" in arg for arg in args):
        return True
    for i, arg in enumerate(args):
        if arg.startswith("--transport="):
            return arg.split("=", 1)[1].strip().lower() in _HTTP_TRANSPORTS
        if arg in {"--transport", "-t"} and i + 1 < len(args):
            return args[i + 1].strip().lower() in _HTTP_TRANSPORTS
    return False


def apply_http_rich_logging() -> None:
    """Disable FastMCP Rich/ANSI logs when serving HTTP.

    FastMCP configures its logger at import time. The CLI imports FastMCP
    before ``server.py``, so we both set the env var and reconfigure the
    already-created singleton. Call after ``import fastmcp``.
    """
    if not is_http_mode():
        return
    os.environ["FASTMCP_ENABLE_RICH_LOGGING"] = "false"
    import fastmcp
    from fastmcp.utilities.logging import configure_logging

    fastmcp.settings.enable_rich_logging = False
    configure_logging(level=fastmcp.settings.log_level)
    logger.debug("FastMCP rich logging enabled: %s", fastmcp.settings.enable_rich_logging)


def _get_required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigError(f"Missing required environment variable: {name}")
    return value


def _get_url_env(name: str) -> str:
    """Return a required env var that must be an http(s) URL."""
    return _validate_url(name, _get_required_env(name))


def _get_optional_url_env(name: str) -> str | None:
    """Return an optional env var that must be an http(s) URL when set."""
    value = os.getenv(name, "").strip()
    if not value:
        return None
    return _validate_url(name, value)


def _validate_url(name: str, value: str) -> str:
    value = value.rstrip("/")
    # Checked first so that no later message can echo a password. Any "@" counts: an
    # unescaped "/", "?" or "#" in a password moves the "@" out of the host part.
    if "@" in value:
        hint = (
            " Basic auth is not supported; a Kubecost API key belongs in KUBECOST_API_KEY."
            if name == "KUBECOST_BASE_URL"
            else ""
        )
        raise ConfigError(
            f"Invalid URL for {name}: remove the user name or password from it. A URL containing '@' "
            f"is refused because credentials in it would be written to the logs.{hint}"
        )
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(f"Invalid URL for {name}: {value!r} (expected http(s)://host[...])")
    return value


def _get_external_url() -> str:
    """Return the public MCP origin from ``MCP_EXTERNAL_URL``.

    Production origins must use HTTPS. Plain HTTP is accepted only for
    localhost so the complete OAuth flow remains testable without TLS. Paths,
    credentials, queries, and fragments are rejected because all public paths
    are fixed by the server.
    """
    value = _get_required_env("MCP_EXTERNAL_URL").rstrip("/")
    parsed = urlparse(value)
    is_local_http = (
        parsed.scheme == "http"
        and parsed.hostname is not None
        and (parsed.hostname == "localhost" or parsed.hostname.startswith("127."))
    )
    if parsed.scheme != "https" and not is_local_http:
        raise ConfigError("Invalid MCP_EXTERNAL_URL: expected an https:// origin (http:// is allowed on localhost)")
    if not parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ConfigError("Invalid MCP_EXTERNAL_URL: expected an origin like https://kubecost.example.com")
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        raise ConfigError("Invalid MCP_EXTERNAL_URL: paths, query strings, and fragments are not allowed")
    return f"{parsed.scheme}://{parsed.netloc}"


def _get_ssl_verify_env() -> bool | str:
    """Return the httpx ssl verify value from KUBECOST_SSL_VERIFY / SSL_CA_BUNDLE.

    SSL_CA_BUNDLE=/path/to/ca.crt  → use that bundle (implies verify=True)
    KUBECOST_SSL_VERIFY=false               → disable verification (insecure)
    (default)                      → True (httpx default)
    """
    ca_bundle = os.getenv("SSL_CA_BUNDLE", "").strip()
    if ca_bundle:
        return ca_bundle
    return _get_bool_env("KUBECOST_SSL_VERIFY", True)


def _get_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name, str(default)).strip().lower()
    if raw in ("1", "true", "yes"):
        return True
    if raw in ("0", "false", "no"):
        return False
    raise ConfigError(f"Invalid boolean for {name}: {raw!r} (expected true/false)")


def _get_int_env(name: str, default: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"Invalid integer for {name}: {raw}") from exc


def _get_float_env(name: str, default: float) -> float:
    raw = os.getenv(name, str(default)).strip()
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"Invalid float for {name}: {raw}") from exc


def _get_auth_mode() -> AuthMode:
    """Parse AUTH_MODE from environment, defaulting to 'none'."""
    raw = os.getenv("AUTH_MODE", "none").strip().lower()
    if raw == "both":
        raise ConfigError("AUTH_MODE='both' was removed; set AUTH_MODE=oidc and REQUIRE_CLIENT_API_KEY=true")
    try:
        return AuthMode(raw)
    except ValueError as exc:
        valid = ", ".join(m.value for m in AuthMode)
        raise ConfigError(f"Invalid AUTH_MODE: {raw!r} (expected one of: {valid})") from exc


def _get_oidc_scopes() -> list[str]:
    """Parse OIDC_REQUIRED_SCOPES as comma-separated list."""
    raw = os.getenv("OIDC_REQUIRED_SCOPES", "openid,profile").strip()
    return [s.strip() for s in raw.split(",") if s.strip()]


def _get_oidc_json_str_list(env_name: str) -> list[str] | None:
    """Parse an optional JSON array of non-empty strings from an env var."""
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return None
    try:
        values = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{env_name} must be a JSON array of non-empty strings") from exc
    if not isinstance(values, list) or not all(isinstance(value, str) and value.strip() for value in values):
        raise ConfigError(f"{env_name} must be a JSON array of non-empty strings")
    return [value.strip() for value in values]


def _get_oidc_allowed_client_redirect_uris() -> list[str] | None:
    """Parse an optional JSON allowlist for downstream MCP-client redirects."""
    return _get_oidc_json_str_list("OIDC_ALLOWED_CLIENT_REDIRECT_URIS")


_DEFAULT_OIDC_STORAGE_PATH = "/var/lib/mcp-kubecost/oauth"


def _get_oidc_storage_path() -> str:
    """Return the normalized absolute directory used for encrypted OAuth state.

    Reject ``..`` outright rather than silently resolving it, then normalize so
    the stored value is stable
    (no trailing slash, no ``.`` segments).

    The nesting requirement is not cosmetic. ``build_oidc_provider()`` calls
    ``shutil.rmtree()`` on this directory when the storage encryption key is
    ephemeral, so a stray ``/`` or ``/var`` here would turn startup into a
    destructive operation against the container filesystem.

    Canonicalizing from segments rather than via ``os.path.normpath()`` is
    deliberate: POSIX gives a leading ``//`` implementation-defined meaning and
    ``normpath`` preserves it, so ``//var//lib//oauth`` would survive as
    ``//var/lib/oauth``. ``..`` is rejected above rather than resolved, so there is
    nothing left for ``normpath`` to do here.
    """
    raw = os.getenv("OIDC_STORAGE_PATH", _DEFAULT_OIDC_STORAGE_PATH).strip()
    if not raw or not os.path.isabs(raw):
        raise ConfigError(f"Invalid OIDC_STORAGE_PATH: {raw!r} (expected an absolute path)")
    if ".." in raw:
        raise ConfigError(f"Invalid OIDC_STORAGE_PATH: {raw!r} (must not contain '..')")
    segments = [segment for segment in raw.split("/") if segment and segment != "."]
    if len(segments) < 2:
        raise ConfigError(
            f"Invalid OIDC_STORAGE_PATH: {raw!r} "
            f"(expected a nested directory such as {_DEFAULT_OIDC_STORAGE_PATH}, "
            "not a filesystem root or top-level directory)"
        )
    return "/" + "/".join(segments)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load and cache settings from environment."""
    kubecost_base_url = _get_optional_url_env("KUBECOST_BASE_URL")

    auth_mode = _get_auth_mode()

    # Validate that OIDC vars are present when OIDC is enabled
    oidc_issuer_url: str | None = os.getenv("OIDC_ISSUER_URL", "").strip() or None
    oidc_client_id: str | None = os.getenv("OIDC_CLIENT_ID", "").strip() or None
    oidc_client_secret: str | None = os.getenv("OIDC_CLIENT_SECRET", "").strip() or None
    oidc_audience: str | None = os.getenv("OIDC_AUDIENCE", "").strip() or None
    external_url: str | None = os.getenv("MCP_EXTERNAL_URL", "").strip() or None
    oidc_jwt_signing_key: str | None = os.getenv("OIDC_JWT_SIGNING_KEY", "").strip() or None
    oidc_storage_encryption_key: str | None = os.getenv("OIDC_STORAGE_ENCRYPTION_KEY", "").strip() or None

    if auth_mode == AuthMode.OIDC:
        missing = []
        if not oidc_issuer_url:
            missing.append("OIDC_ISSUER_URL")
        if not oidc_client_id:
            missing.append("OIDC_CLIENT_ID")
        if not oidc_client_secret:
            missing.append("OIDC_CLIENT_SECRET")
        if not external_url:
            missing.append("MCP_EXTERNAL_URL")
        if missing:
            raise ConfigError(f"AUTH_MODE={auth_mode.value} requires: {', '.join(missing)}")

        oidc_issuer_url = _get_url_env("OIDC_ISSUER_URL")
        external_url = _get_external_url()

        if oidc_jwt_signing_key is not None and len(oidc_jwt_signing_key) < 32:
            raise ConfigError("OIDC_JWT_SIGNING_KEY must be at least 32 characters")
        if oidc_storage_encryption_key is not None:
            try:
                Fernet(oidc_storage_encryption_key.encode())
            except Exception as exc:
                raise ConfigError(
                    "OIDC_STORAGE_ENCRYPTION_KEY is not a valid Fernet key "
                    f"(expected a 32-byte URL-safe base64 string, e.g. from `python -c "
                    f'"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`): {exc}'
                ) from exc

        # oidc_ephemeral_keys is not "did we generate any key" — it is "is the OAuth
        # state on disk now unreadable". build_oidc_provider() rmtree()s the storage
        # directory when it is True (see config/oidc.py), so only a key whose absence
        # invalidates persisted state may set it.
        ephemeral = False
        if oidc_jwt_signing_key is None:
            oidc_jwt_signing_key = secrets.token_hex(32)
            # Deliberately does NOT set ephemeral. A fresh signing key only invalidates
            # tokens already issued to clients; the encrypted client registrations on
            # disk were never signed with it and stay readable. Keep them and let
            # clients re-authorize — wiping them here would be an over-broad reaction.
            logger.warning("OIDC_JWT_SIGNING_KEY is not set — using an ephemeral key")
        if oidc_storage_encryption_key is None:
            oidc_storage_encryption_key = Fernet.generate_key().decode()
            # A new random Fernet key cannot decrypt state written under the previous
            # one, so every read would fail. The directory has to be discarded.
            ephemeral = True
            logger.warning("OIDC_STORAGE_ENCRYPTION_KEY is not set — using an ephemeral key")
    else:
        ephemeral = False

    # AUTH_MODE=api_key is the same gate as REQUIRE_CLIENT_API_KEY=true.
    require_client_api_key = _get_bool_env("REQUIRE_CLIENT_API_KEY", False) or auth_mode == AuthMode.API_KEY
    request_timeout_seconds = _get_float_env("REQUEST_TIMEOUT_SECONDS", 300.0)
    if request_timeout_seconds <= 0:
        raise ConfigError("REQUEST_TIMEOUT_SECONDS must be greater than 0")
    tool_call_timeout_seconds = _get_float_env("MCP_TOOL_CALL_TIMEOUT_SECONDS", 600.0)
    if tool_call_timeout_seconds <= 0:
        raise ConfigError("MCP_TOOL_CALL_TIMEOUT_SECONDS must be greater than 0")
    retry_count = _get_int_env("REQUEST_RETRY_COUNT", 2)
    if retry_count < 0:
        raise ConfigError("REQUEST_RETRY_COUNT must be 0 or greater")
    rate_limit_requests_per_second = _get_float_env("MCP_RATE_LIMIT_REQUESTS_PER_SECOND", 10.0)
    if rate_limit_requests_per_second <= 0:
        raise ConfigError("MCP_RATE_LIMIT_REQUESTS_PER_SECOND must be greater than 0")
    rate_limit_burst_capacity = _get_int_env("MCP_RATE_LIMIT_BURST_CAPACITY", 20)
    if rate_limit_burst_capacity <= 0:
        raise ConfigError("MCP_RATE_LIMIT_BURST_CAPACITY must be greater than 0")
    max_concurrent_tool_calls = _get_int_env("MCP_MAX_CONCURRENT_TOOL_CALLS", 10)
    if max_concurrent_tool_calls <= 0:
        raise ConfigError("MCP_MAX_CONCURRENT_TOOL_CALLS must be greater than 0")

    # Whether the view-scoped tools expose ``view_id`` (see register_kubecost_tools). Only
    # for a view-scoped API in front of Kubecost; plain Kubecost has no views.
    enable_view_id_support = _get_bool_env("ENABLE_VIEW_ID_SUPPORT", False)
    # DEFAULT_VIEW_ID pinned one view for every caller. Removed so an omitted view_id
    # means the caller's own default view, as on the API itself. Warn rather than fail
    # so a deployment that still sets it keeps starting.
    if os.getenv("DEFAULT_VIEW_ID", "").strip():
        logger.warning(
            "DEFAULT_VIEW_ID is no longer supported and is ignored. Set ENABLE_VIEW_ID_SUPPORT=true "
            "to expose view_id; an omitted view_id uses the caller's default view."
        )

    return Settings(
        kubecost_base_url=kubecost_base_url,
        kubecost_api_base_path=os.getenv("KUBECOST_API_BASE_PATH", "/model").strip().rstrip("/"),
        KUBECOST_API_KEY=os.getenv("KUBECOST_API_KEY", "").strip() or None,
        require_client_api_key=require_client_api_key,
        ssl_verify=_get_ssl_verify_env(),
        request_timeout_seconds=request_timeout_seconds,
        tool_call_timeout_seconds=tool_call_timeout_seconds,
        retry_count=retry_count,
        default_window=os.getenv("DEFAULT_WINDOW", "15d").strip(),
        enable_view_id_support=enable_view_id_support,
        log_level=os.getenv("FASTMCP_LOG_LEVEL", "INFO").upper(),
        rate_limit_requests_per_second=rate_limit_requests_per_second,
        rate_limit_burst_capacity=rate_limit_burst_capacity,
        max_concurrent_tool_calls=max_concurrent_tool_calls,
        auth_mode=auth_mode,
        oidc_issuer_url=oidc_issuer_url,
        oidc_client_id=oidc_client_id,
        oidc_client_secret=oidc_client_secret,
        oidc_audience=oidc_audience,
        external_url=external_url,
        oidc_required_scopes=_get_oidc_scopes(),
        oidc_allowed_client_redirect_uris=_get_oidc_allowed_client_redirect_uris(),
        oidc_storage_path=_get_oidc_storage_path(),
        oidc_jwt_signing_key=oidc_jwt_signing_key,
        oidc_storage_encryption_key=oidc_storage_encryption_key,
        oidc_ephemeral_keys=ephemeral,
    )
