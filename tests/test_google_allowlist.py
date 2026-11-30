import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from notmuchproxy.config import google_allowed_email
from notmuchproxy.google_allowlist import AllowedGoogleAccount


@pytest.mark.parametrize(
    ("claims", "allowed"),
    [
        ({"aud": "client", "email": "USER@example.com", "email_verified": True}, True),
        ({"aud": "client", "email": "user@example.com", "email_verified": "true"}, True),
        ({"aud": "other", "email": "user@example.com", "email_verified": True}, False),
        ({"aud": "client", "email": "other@example.com", "email_verified": True}, False),
        ({"aud": "client", "email": "user@example.com", "email_verified": "false"}, False),
        ({"aud": "client", "email": "user@example.com"}, False),
    ],
)
def test_google_account_validation(claims: dict[str, object], allowed: bool) -> None:
    verifier = AllowedGoogleAccount("client", "user@example.com")
    with patch(
        "fastmcp.server.auth.providers.google.GoogleTokenVerifier.verify_token",
        new=AsyncMock(return_value=SimpleNamespace(claims=claims)),
    ):
        assert (asyncio.run(verifier.verify_token("opaque")) is not None) is allowed


def test_allowlist_requires_google_oidc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTMUCHPROXY_GOOGLE_ALLOWED_EMAIL", "user@example.com")
    monkeypatch.delenv("NOTMUCHPROXY_OIDC_CONFIG_URL", raising=False)
    with pytest.raises(RuntimeError):
        google_allowed_email()


def test_google_proxy_requests_offline_access() -> None:
    from notmuchproxy.auth import _build_mcp_auth  # pyright: ignore[reportPrivateUsage]
    from notmuchproxy.config import OidcConfig

    config = OidcConfig(
        config_url="https://accounts.google.com/.well-known/openid-configuration",
        client_id="client",
        client_secret="secret",
        public_url="https://example.com",
    )
    with (
        patch("notmuchproxy.auth.oidc_config", return_value=config),
        patch("notmuchproxy.auth.google_allowed_email", return_value="user@example.com"),
        patch("fastmcp.server.auth.oidc_proxy.OIDCProxy") as proxy,
    ):
        _build_mcp_auth()
        assert proxy.call_args.kwargs["extra_authorize_params"] == {
            "access_type": "offline",
            "prompt": "consent",
        }
