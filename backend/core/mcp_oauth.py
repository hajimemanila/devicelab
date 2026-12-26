"""Single-owner Opt-in OAuth 2.1 provider for DeviceLab Streamable HTTP MCP."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import os
import secrets
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl

DEFAULT_AUTH_CODE_TTL_SEC = 120
DEFAULT_ACCESS_TOKEN_TTL_SEC = 3600
DEFAULT_REFRESH_TOKEN_TTL_SEC = 86400 * 7
MAX_REFRESH_TOKENS = 32
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SEC = 60.0
DEFAULT_APPROVAL_TTL_SEC = 180
MAX_PENDING_APPROVALS = 32
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

OAUTH_APPROVAL_CSP = (
    "default-src 'none'; "
    "style-src 'none'; "
    "script-src 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'"
)


def approval_response_headers() -> dict[str, str]:
    """Security headers for the Strict-CSP OAuth approval form."""
    return {
        "Content-Security-Policy": OAUTH_APPROVAL_CSP,
        "X-Frame-Options": "DENY",
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
    }


def validate_oauth_issuer_url(
    url: str, *, allow_http_loopback: bool | None = None
) -> str:
    """Enforce HTTPS for OAuth issuer URL, with opt-in HTTP loopback exception."""
    cleaned = (url or "").strip().rstrip("/")
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("OAuth issuer URL must include a valid host")
    if scheme == "https":
        return cleaned
    if scheme == "http":
        loopback_ok = (
            allow_http_loopback
            if allow_http_loopback is not None
            else os.environ.get("DEVICELAB_OAUTH_ALLOW_HTTP_LOOPBACK", "0").strip() == "1"
        )
        if loopback_ok and host in _LOOPBACK_HOSTS:
            return cleaned
        raise ValueError(
            "OAuth --public-url must use https:// "
            "(set DEVICELAB_OAUTH_ALLOW_HTTP_LOOPBACK=1 for local loopback testing)"
        )
    raise ValueError("OAuth issuer URL must use https://")


def build_transport_security_settings(
    public_url: str | None = None,
) -> TransportSecuritySettings:
    """Build FastMCP TransportSecuritySettings allowing loopback + optional --public-url host."""
    allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    allowed_origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]

    if public_url is not None and public_url.strip():
        parsed = urlparse(public_url.strip())
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        if scheme not in {"http", "https"} or not host:
            raise ValueError("public_url must be a valid http(s) URL with a host")
        host_token = f"[{host}]" if ":" in host else host
        for entry in (host_token, f"{host_token}:*"):
            if entry not in allowed_hosts:
                allowed_hosts.append(entry)
        for origin in (f"{scheme}://{host_token}", f"{scheme}://{host_token}:*"):
            if origin not in allowed_origins:
                allowed_origins.append(origin)

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


@dataclass(frozen=True)
class _PendingApproval:
    client_id: str
    redirect_uri: str
    state: str | None
    code_challenge: str
    scopes: list[str]
    expires_at: float


@dataclass(frozen=True)
class OAuthConfig:
    """Configuration for single-owner OAuth 2.1 mode."""

    client_id: str
    client_secret: str
    redirect_uris: frozenset[str]
    operator_token: str

    def __post_init__(self) -> None:
        if not self.client_id.strip():
            raise ValueError("DEVICELAB_OAUTH_CLIENT_ID must be non-empty")
        if not self.client_secret.strip():
            raise ValueError("DEVICELAB_OAUTH_CLIENT_SECRET must be non-empty")
        if not self.redirect_uris:
            raise ValueError("DEVICELAB_OAUTH_REDIRECT_URIS must contain at least one URI")
        if not self.operator_token.strip():
            raise ValueError("DEVICELAB_API_TOKEN must be non-empty in oauth mode")


def load_oauth_config_from_env() -> OAuthConfig:
    """Load required OAuth 2.1 env vars; raise ValueError (fail-fast) if any are missing."""
    client_id = os.environ.get("DEVICELAB_OAUTH_CLIENT_ID", "").strip()
    client_secret = os.environ.get("DEVICELAB_OAUTH_CLIENT_SECRET", "").strip()
    raw_redirects = os.environ.get("DEVICELAB_OAUTH_REDIRECT_URIS", "")
    redirects = frozenset(u.strip() for u in raw_redirects.split(",") if u.strip())
    operator_token = os.environ.get("DEVICELAB_API_TOKEN", "").strip()

    missing: list[str] = []
    if not client_id:
        missing.append("DEVICELAB_OAUTH_CLIENT_ID")
    if not client_secret:
        missing.append("DEVICELAB_OAUTH_CLIENT_SECRET")
    if not redirects:
        missing.append("DEVICELAB_OAUTH_REDIRECT_URIS")
    if not operator_token:
        missing.append("DEVICELAB_API_TOKEN")
    if missing:
        raise ValueError(f"Missing required OAuth environment variables: {', '.join(missing)}")

    return OAuthConfig(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uris=redirects,
        operator_token=operator_token,
    )


def create_oauth_auth_settings(
    *,
    issuer_url: str,
    resource_server_url: str | None = None,
) -> AuthSettings:
    """Build FastMCP AuthSettings with DCR disabled."""
    resolved_resource = resource_server_url or issuer_url
    return AuthSettings(
        issuer_url=AnyHttpUrl(issuer_url),
        resource_server_url=AnyHttpUrl(resolved_resource),
        client_registration_options=ClientRegistrationOptions(enabled=False),
        revocation_options=RevocationOptions(enabled=True),
    )


def _pkce_s256(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class SingleOwnerOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """In-memory single-owner OAuth 2.1 provider with PKCE S256 and refresh rotation."""

    def __init__(
        self,
        config: OAuthConfig,
        *,
        clock: Callable[[], float] | None = None,
        auth_code_ttl_sec: int = DEFAULT_AUTH_CODE_TTL_SEC,
        access_token_ttl_sec: int = DEFAULT_ACCESS_TOKEN_TTL_SEC,
        refresh_token_ttl_sec: int = DEFAULT_REFRESH_TOKEN_TTL_SEC,
        max_refresh_tokens: int = MAX_REFRESH_TOKENS,
        max_failed_attempts: int = MAX_FAILED_ATTEMPTS,
        lockout_sec: float = LOCKOUT_SEC,
    ) -> None:
        self._config = config
        self._clock = clock or time.time
        self._auth_code_ttl = int(auth_code_ttl_sec)
        self._access_token_ttl = int(access_token_ttl_sec)
        self._refresh_token_ttl = int(refresh_token_ttl_sec)
        self._max_refresh_tokens = max(1, int(max_refresh_tokens))
        self._max_failed_attempts = max(1, int(max_failed_attempts))
        self._lockout_sec = float(lockout_sec)

        self._client = OAuthClientInformationFull(
            client_id=config.client_id,
            client_secret=config.client_secret,
            redirect_uris=[AnyUrl(u) for u in sorted(config.redirect_uris)],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="client_secret_post",
        )
        self._auth_codes: dict[str, AuthorizationCode] = {}
        self._access_tokens: dict[str, AccessToken] = {}
        self._refresh_tokens: OrderedDict[str, RefreshToken] = OrderedDict()
        self._pending_approvals: OrderedDict[str, _PendingApproval] = OrderedDict()
        self._failed_attempts: int = 0
        self._locked_until: float = 0.0

    def _is_locked(self) -> bool:
        return self._clock() < self._locked_until

    def _record_failure(self) -> None:
        self._failed_attempts += 1
        if self._failed_attempts >= self._max_failed_attempts:
            self._locked_until = self._clock() + self._lockout_sec
            self._failed_attempts = 0

    def _reset_failures(self) -> None:
        self._failed_attempts = 0
        self._locked_until = 0.0

    def verify_operator_token(self, candidate: str) -> bool:
        """Constant-time operator token check with 5-attempt / 60s lockout."""
        if self._is_locked():
            return False
        ok = bool(candidate) and hmac.compare_digest(
            candidate.encode("utf-8"), self._config.operator_token.encode("utf-8")
        )
        if ok:
            self._reset_failures()
        else:
            self._record_failure()
        return ok

    def verify_client_secret(self, client_id: str, candidate_secret: str) -> bool:
        """Constant-time client_secret check with 5-attempt / 60s lockout."""
        if self._is_locked():
            return False
        id_ok = hmac.compare_digest(
            client_id.encode("utf-8"), self._config.client_id.encode("utf-8")
        )
        sec_ok = bool(candidate_secret) and hmac.compare_digest(
            candidate_secret.encode("utf-8"), self._config.client_secret.encode("utf-8")
        )
        ok = id_ok and sec_ok
        if ok:
            self._reset_failures()
        else:
            self._record_failure()
        return ok

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if hmac.compare_digest(
            client_id.encode("utf-8"), self._config.client_id.encode("utf-8")
        ):
            return self._client
        return None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        raise NotImplementedError("Dynamic client registration is disabled")

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if self._is_locked():
            raise AuthorizeError(
                error="access_denied", error_description="Temporarily locked out"
            )
        if client.client_id != self._config.client_id:
            raise AuthorizeError(error="unauthorized_client", error_description="Unknown client")
        redirect_str = str(params.redirect_uri)
        if redirect_str not in self._config.redirect_uris:
            raise AuthorizeError(
                error="invalid_request", error_description="Disallowed redirect_uri"
            )
        if not params.code_challenge:
            raise AuthorizeError(
                error="invalid_request", error_description="PKCE code_challenge required"
            )
        now = self._clock()
        code = secrets.token_urlsafe(32)
        self._auth_codes[code] = AuthorizationCode(
            code=code,
            scopes=list(params.scopes or []),
            expires_at=now + self._auth_code_ttl,
            client_id=client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        sep = "&" if "?" in redirect_str else "?"
        state_part = f"&state={params.state}" if params.state else ""
        return f"{redirect_str}{sep}code={code}{state_part}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code_obj = self._auth_codes.get(authorization_code)
        if code_obj is None:
            return None
        if code_obj.client_id != client.client_id or code_obj.expires_at < self._clock():
            self._auth_codes.pop(authorization_code, None)
            return None
        return code_obj

    def _issue_tokens(
        self, *, client_id: str, scopes: list[str], resource: str | None = None
    ) -> OAuthToken:
        now = int(self._clock())
        access_str = secrets.token_urlsafe(32)
        refresh_str = secrets.token_urlsafe(32)
        self._access_tokens[access_str] = AccessToken(
            token=access_str,
            client_id=client_id,
            scopes=list(scopes),
            expires_at=now + self._access_token_ttl,
            resource=resource,
        )
        self._refresh_tokens[refresh_str] = RefreshToken(
            token=refresh_str,
            client_id=client_id,
            scopes=list(scopes),
            expires_at=now + self._refresh_token_ttl,
            resource=resource,
        )
        while len(self._refresh_tokens) > self._max_refresh_tokens:
            self._refresh_tokens.popitem(last=False)
        return OAuthToken(
            access_token=access_str,
            token_type="Bearer",
            expires_in=self._access_token_ttl,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh_str,
        )

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
        code_verifier: str | None = None,
    ) -> OAuthToken:
        # Single-use consumption
        stored = self._auth_codes.pop(authorization_code.code, None)
        if stored is None or stored.expires_at < self._clock():
            raise TokenError(error="invalid_grant", error_description="Invalid or expired code")
        if stored.client_id != client.client_id:
            raise TokenError(error="invalid_grant", error_description="Client mismatch")
        if code_verifier is not None:
            computed = _pkce_s256(code_verifier)
            if not hmac.compare_digest(computed, stored.code_challenge):
                raise TokenError(
                    error="invalid_grant", error_description="PKCE verification failed"
                )
        return self._issue_tokens(
            client_id=client.client_id, scopes=stored.scopes, resource=stored.resource
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        rt = self._refresh_tokens.get(refresh_token)
        if rt is None:
            return None
        if rt.client_id != client.client_id or (
            rt.expires_at is not None and rt.expires_at < self._clock()
        ):
            self._refresh_tokens.pop(refresh_token, None)
            return None
        return rt

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        # Rotate: remove old refresh token immediately
        stored = self._refresh_tokens.pop(refresh_token.token, None)
        if stored is None:
            raise TokenError(error="invalid_grant", error_description="Invalid refresh token")
        if stored.client_id != client.client_id:
            raise TokenError(error="invalid_grant", error_description="Client mismatch")
        if stored.expires_at is not None and stored.expires_at < self._clock():
            raise TokenError(error="invalid_grant", error_description="Expired refresh token")
        effective_scopes = scopes or stored.scopes
        return self._issue_tokens(
            client_id=client.client_id, scopes=effective_scopes, resource=stored.resource
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        # Strict OAuth-only: never accept DEVICELAB_API_TOKEN directly as an MCP Bearer token.
        at = self._access_tokens.get(token)
        if at is None:
            return None
        if at.expires_at is not None and at.expires_at < self._clock():
            self._access_tokens.pop(token, None)
            return None
        return at

    async def revoke_token(self, token: Any) -> None:
        raw = getattr(token, "token", token)
        if isinstance(raw, str):
            self._access_tokens.pop(raw, None)
            self._refresh_tokens.pop(raw, None)

    def create_approval_challenge(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        state: str | None = None,
        scopes: list[str] | None = None,
    ) -> tuple[str, str]:
        """Issue a single-use CSRF nonce and Strict-CSP HTML approval form."""
        if not hmac.compare_digest(
            client_id.encode("utf-8"), self._config.client_id.encode("utf-8")
        ):
            raise AuthorizeError(error="unauthorized_client", error_description="Unknown client")
        if redirect_uri not in self._config.redirect_uris:
            raise AuthorizeError(
                error="invalid_request", error_description="Disallowed redirect_uri"
            )
        if not code_challenge:
            raise AuthorizeError(
                error="invalid_request", error_description="PKCE code_challenge required"
            )
        nonce = secrets.token_urlsafe(32)
        self._pending_approvals[nonce] = _PendingApproval(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=code_challenge,
            scopes=list(scopes or []),
            expires_at=self._clock() + DEFAULT_APPROVAL_TTL_SEC,
        )
        while len(self._pending_approvals) > MAX_PENDING_APPROVALS:
            self._pending_approvals.popitem(last=False)

        safe_client = html.escape(client_id, quote=True)
        safe_redirect = html.escape(redirect_uri, quote=True)
        safe_nonce = html.escape(nonce, quote=True)
        body = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<title>DeviceLab OAuth Approval</title></head><body>"
            "<h1>Approve DeviceLab MCP Access</h1>"
            f"<p>Client: <code>{safe_client}</code></p>"
            f"<p>Redirect: <code>{safe_redirect}</code></p>"
            "<form method='post' action='/oauth/approve'>"
            f"<input type='hidden' name='csrf_nonce' value='{safe_nonce}'>"
            "<label>Operator Token: "
            "<input type='password' name='operator_token' autocomplete='off' required>"
            "</label>"
            "<button type='submit'>Approve</button>"
            "</form></body></html>"
        )
        return nonce, body

    def complete_approval_challenge(
        self, *, csrf_nonce: str, operator_token: str
    ) -> tuple[int, dict[str, str]]:
        """Validate CSRF nonce + operator token (with lockout) and mint auth code."""
        if self._is_locked():
            return 429, {"error": "Temporarily locked out"}
        pending = self._pending_approvals.pop(csrf_nonce, None)
        if pending is None or pending.expires_at < self._clock():
            self._record_failure()
            return 403, {"error": "Invalid or expired CSRF nonce"}
        if not self.verify_operator_token(operator_token):
            if self._is_locked():
                return 429, {"error": "Temporarily locked out"}
            return 403, {"error": "Invalid operator token"}

        now = self._clock()
        code = secrets.token_urlsafe(32)
        self._auth_codes[code] = AuthorizationCode(
            code=code,
            scopes=list(pending.scopes),
            expires_at=now + self._auth_code_ttl,
            client_id=pending.client_id,
            code_challenge=pending.code_challenge,
            redirect_uri=AnyUrl(pending.redirect_uri),
            redirect_uri_provided_explicitly=True,
            resource=None,
        )
        sep = "&" if "?" in pending.redirect_uri else "?"
        state_part = f"&state={pending.state}" if pending.state else ""
        return 302, {"Location": f"{pending.redirect_uri}{sep}code={code}{state_part}"}
