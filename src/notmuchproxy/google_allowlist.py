"""Restrict Google OAuth to a single verified account and client."""

from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.providers.google import GoogleTokenVerifier


class AllowedGoogleAccount(GoogleTokenVerifier):
    def __init__(self, client_id: str, allowed_email: str) -> None:
        super().__init__(required_scopes=["openid", "email"])
        self.expected_client_id = client_id
        self.allowed_email = allowed_email.casefold()

    async def verify_token(self, token: str) -> AccessToken | None:
        result = await super().verify_token(token)
        if result is None:
            return None
        claims = result.claims or {}
        verified = claims.get("email_verified")
        if verified is not True and verified != "true":
            return None
        if claims.get("aud") != self.expected_client_id:
            return None
        if str(claims.get("email") or "").casefold() != self.allowed_email:
            return None
        return result
