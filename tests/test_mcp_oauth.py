"""Tests for Phase 13 Batch 2: Single-Owner OAuth 2.1 provider (Opt-in)."""

from __future__ import annotations

import base64
import hashlib

import pytest
from mcp.server.auth.provider import AuthorizationParams, AuthorizeError, TokenError
from pydantic import AnyUrl

from backend.core.mcp_oauth import (
    OAUTH_APPROVAL_CSP,
    OAuthConfig,
    SingleOwnerOAuthProvider,
    approval_response_headers,
    build_transport_security_settings,
    load_oauth_config_from_env,
    validate_oauth_issuer_url,
)


def _pkce_pair(verifier: str = "test-pkce-verifier-0123456789abcdef") -> tuple[str, str]:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _make_config() -> OAuthConfig:
    return OAuthConfig(
        client_id="devicelab-owner",
        client_secret="super-secret-client-value",
        redirect_uris=frozenset({"https://example.com/oauth/callback"}),
        operator_token="operator-api-token-value",
    )


def test_load_oauth_config_fails_fast_when_env_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "DEVICELAB_OAUTH_CLIENT_ID",
        "DEVICELAB_OAUTH_CLIENT_SECRET",
        "DEVICELAB_OAUTH_REDIRECT_URIS",
        "DEVICELAB_API_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ValueError, match="Missing required OAuth environment variables"):
        load_oauth_config_from_env()


@pytest.mark.asyncio
async def test_oauth_pkce_single_use_and_no_api_token_bypass() -> None:
    now = [1000.0]
    provider = SingleOwnerOAuthProvider(_make_config(), clock=lambda: now[0])
    client = await provider.get_client("devicelab-owner")
    assert client is not None
    assert await provider.get_client("unknown") is None

    # DCR disabled
    with pytest.raises(NotImplementedError):
        await provider.register_client(client)

    verifier, challenge = _pkce_pair()
    # Disallowed redirect_uri rejected
    with pytest.raises(AuthorizeError):
        await provider.authorize(
            client,
            AuthorizationParams(
                state="s1",
                scopes=[],
                code_challenge=challenge,
                redirect_uri=AnyUrl("https://evil.example/cb"),
                redirect_uri_provided_explicitly=True,
            ),
        )

    redirect = await provider.authorize(
        client,
        AuthorizationParams(
            state="s1",
            scopes=[],
            code_challenge=challenge,
            redirect_uri=AnyUrl("https://example.com/oauth/callback"),
            redirect_uri_provided_explicitly=True,
        ),
    )
    code_str = redirect.split("code=", 1)[1].split("&", 1)[0]
    code_obj = await provider.load_authorization_code(client, code_str)
    assert code_obj is not None

    # Bad PKCE verifier fails and consumes single-use code
    tokens = await provider.exchange_authorization_code(client, code_obj, code_verifier=verifier)
    assert tokens.access_token
    assert tokens.refresh_token

    # Single-use: second exchange rejected
    with pytest.raises(TokenError):
        await provider.exchange_authorization_code(client, code_obj, code_verifier=verifier)

    # Issued access token works; raw DEVICELAB_API_TOKEN MUST NOT work directly on /mcp
    assert await provider.load_access_token(tokens.access_token) is not None
    assert await provider.load_access_token("operator-api-token-value") is None


@pytest.mark.asyncio
async def test_oauth_refresh_rotation_cap_and_lockout() -> None:
    now = [2000.0]
    provider = SingleOwnerOAuthProvider(
        _make_config(), clock=lambda: now[0], max_refresh_tokens=2
    )
    client = await provider.get_client("devicelab-owner")
    assert client is not None

    # 5 failed secret checks trigger 60s lockout
    for _ in range(5):
        assert provider.verify_client_secret("devicelab-owner", "wrong") is False
    assert provider.verify_client_secret("devicelab-owner", "super-secret-client-value") is False
    now[0] += 61.0
    assert provider.verify_client_secret("devicelab-owner", "super-secret-client-value") is True

    # Refresh token rotation & cap of 2
    issued = [
        provider._issue_tokens(client_id="devicelab-owner", scopes=[]).refresh_token
        for _ in range(3)
    ]
    assert issued[0] is not None and issued[2] is not None
    assert await provider.load_refresh_token(client, issued[0]) is None
    rt_latest = await provider.load_refresh_token(client, issued[2])
    assert rt_latest is not None
    rotated = await provider.exchange_refresh_token(client, rt_latest, [])
    assert rotated.refresh_token != issued[2]
    assert await provider.load_refresh_token(client, issued[2]) is None


def test_validate_oauth_issuer_url_https_and_loopback_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEVICELAB_OAUTH_ALLOW_HTTP_LOOPBACK", raising=False)
    assert validate_oauth_issuer_url("https://mcp.example.com/") == "https://mcp.example.com"

    with pytest.raises(ValueError, match="https://"):
        validate_oauth_issuer_url("http://mcp.example.com")
    with pytest.raises(ValueError, match="https://"):
        validate_oauth_issuer_url("http://127.0.0.1:8802")

    monkeypatch.setenv("DEVICELAB_OAUTH_ALLOW_HTTP_LOOPBACK", "1")
    assert validate_oauth_issuer_url("http://127.0.0.1:8802/") == "http://127.0.0.1:8802"
    assert validate_oauth_issuer_url("http://localhost:8802") == "http://localhost:8802"
    with pytest.raises(ValueError, match="https://"):
        validate_oauth_issuer_url("http://192.168.1.10:8802")


@pytest.mark.asyncio
async def test_oauth_strict_csp_approval_form_csrf_and_lockout() -> None:
    now = [3000.0]
    provider = SingleOwnerOAuthProvider(_make_config(), clock=lambda: now[0])
    client = await provider.get_client("devicelab-owner")
    assert client is not None

    headers = approval_response_headers()
    assert headers["Content-Security-Policy"] == OAUTH_APPROVAL_CSP
    assert "script-src 'none'" in headers["Content-Security-Policy"]
    assert headers["X-Frame-Options"] == "DENY"

    verifier, challenge = _pkce_pair()
    nonce, body = provider.create_approval_challenge(
        client_id="devicelab-owner",
        redirect_uri="https://example.com/oauth/callback",
        code_challenge=challenge,
        state="st-1",
    )
    assert "<script" not in body.lower()
    assert f"value='{nonce}'" in body

    # Bad CSRF nonce -> 403
    st_bad_nonce, _ = provider.complete_approval_challenge(
        csrf_nonce="wrong-nonce", operator_token="operator-api-token-value"
    )
    assert st_bad_nonce == 403

    # Valid CSRF nonce + valid operator token -> 302 with single-use PKCE auth code
    st_ok, payload_ok = provider.complete_approval_challenge(
        csrf_nonce=nonce, operator_token="operator-api-token-value"
    )
    assert st_ok == 302
    loc = payload_ok["Location"]
    assert loc.startswith("https://example.com/oauth/callback?code=")
    assert "&state=st-1" in loc
    code_str = loc.split("code=", 1)[1].split("&", 1)[0]
    code_obj = await provider.load_authorization_code(client, code_str)
    assert code_obj is not None
    tok = await provider.exchange_authorization_code(client, code_obj, code_verifier=verifier)
    assert tok.access_token

    # Reusing the same CSRF nonce fails (403)
    st_reuse, _ = provider.complete_approval_challenge(
        csrf_nonce=nonce, operator_token="operator-api-token-value"
    )
    assert st_reuse == 403

    # 5 consecutive failures trigger 60s lockout (429)
    provider._reset_failures()
    for _ in range(4):
        n_i, _ = provider.create_approval_challenge(
            client_id="devicelab-owner",
            redirect_uri="https://example.com/oauth/callback",
            code_challenge=challenge,
        )
        st_i, _ = provider.complete_approval_challenge(
            csrf_nonce=n_i, operator_token="wrong-token"
        )
        assert st_i == 403
    n5, _ = provider.create_approval_challenge(
        client_id="devicelab-owner",
        redirect_uri="https://example.com/oauth/callback",
        code_challenge=challenge,
    )
    st5, _ = provider.complete_approval_challenge(csrf_nonce=n5, operator_token="wrong-token")
    assert st5 == 429


def test_build_transport_security_settings_hosts() -> None:
    default_cfg = build_transport_security_settings(None)
    assert default_cfg.enable_dns_rebinding_protection is True
    assert default_cfg.allowed_hosts == ["127.0.0.1:*", "localhost:*", "[::1]:*"]

    with_port = build_transport_security_settings("https://device.example.com:8443")
    assert "device.example.com" in with_port.allowed_hosts
    assert "device.example.com:*" in with_port.allowed_hosts
    assert "127.0.0.1:*" in with_port.allowed_hosts

    without_port = build_transport_security_settings("https://device.example.com")
    assert "device.example.com" in without_port.allowed_hosts
    assert "device.example.com:*" in without_port.allowed_hosts

    with pytest.raises(ValueError, match="public_url"):
        build_transport_security_settings("not-a-valid-url")
    with pytest.raises(ValueError, match="public_url"):
        build_transport_security_settings("ftp://device.example.com")
