"""Inbound authorisation: restrict the server to specific GitHub accounts.

FastMCP's GitHubProvider proves *that* a caller holds a valid GitHub identity,
not that the identity is one we want. Without the check below, anyone with a
GitHub account could read the owner's health data.
"""

from __future__ import annotations

import logging

import httpx
from fastmcp.server.auth import AccessToken, JWTVerifier
from fastmcp.exceptions import AuthorizationError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware, MiddlewareContext

from .settings import SUBJECT_RE

logger = logging.getLogger(__name__)


class SharedIssuerVerifier(JWTVerifier):
    """JWTVerifier that also requires the claims the shared issuer promises.

    FastMCP checks signature, `iss` and `aud` when configured, and treats `exp`
    as optional; a token without `exp` would never expire. The durable identity
    is `sub` = "github:<numeric id>"; anything else (missing, the pre-migration
    login-as-sub form, another provider) is not a token this server accepts.
    """

    async def load_access_token(self, token: str) -> AccessToken | None:
        access = await super().load_access_token(token)
        if access is None:
            return None
        claims = access.claims or {}
        sub = claims.get("sub")
        if not isinstance(sub, str) or not SUBJECT_RE.fullmatch(sub):
            logger.warning("Rejected token with unusable sub: %r", sub)
            return None
        if not isinstance(claims.get("exp"), (int, float)) or isinstance(claims.get("exp"), bool):
            logger.warning("Rejected token without exp")
            return None
        return access


def build_external_auth(settings, http_client: httpx.AsyncClient | None = None):
    """Verify tokens from the shared authorization server; issue nothing here.

    `audience` makes a token minted for another MCP server fail verification.
    """
    from fastmcp.server.auth import RemoteAuthProvider

    verifier = SharedIssuerVerifier(
        jwks_uri=f"{settings.auth_issuer}/jwks.json",
        issuer=settings.auth_issuer,
        audience=settings.auth_audience,
        algorithm="RS256",
        base_url=settings.base_url,
        http_client=http_client,
    )
    return RemoteAuthProvider(
        token_verifier=verifier,
        authorization_servers=[settings.auth_issuer],
        base_url=settings.base_url,
        resource_name="garmin",
    )


class SubjectAllowlistMiddleware(Middleware):
    """AUTH_MODE=external: allow only `sub` values on the allowlist.

    `sub` is "github:<numeric id>", durable across renames. The informational
    `github_login` claim is deliberately never read here.
    """

    def __init__(self, allowed_subjects) -> None:
        self._allowed = frozenset(allowed_subjects)
        if not self._allowed:
            logger.warning("GARMIN_ALLOWED_SUBJECTS is empty — every request will be denied.")

    async def on_message(self, context: MiddlewareContext, call_next):
        token = get_access_token()
        if token is None:
            raise AuthorizationError("Not authenticated.")

        sub = (token.claims or {}).get("sub")
        if not isinstance(sub, str) or sub not in self._allowed:
            logger.warning("Denied subject: %r", sub)
            raise AuthorizationError("This account is not allowed to use this server.")

        return await call_next(context)


class GitHubAllowlistMiddleware(Middleware):
    """Reject every message from a GitHub login outside the allowlist."""

    def __init__(self, allowed_logins: list[str]) -> None:
        # Compared case-insensitively: GitHub logins are case-preserving but
        # case-insensitive, so "PilarJ" and "pilarj" are the same account.
        self._allowed = {login.casefold() for login in allowed_logins}
        if not self._allowed:
            logger.warning(
                "ALLOWED_GITHUB_LOGINS is empty — every request will be denied."
            )

    async def on_message(self, context: MiddlewareContext, call_next):
        token = get_access_token()
        if token is None:
            raise AuthorizationError("Not authenticated.")

        login = (token.claims or {}).get("login")
        if not login or login.casefold() not in self._allowed:
            logger.warning("Denied GitHub login: %r", login)
            raise AuthorizationError("This account is not allowed to use this server.")

        return await call_next(context)
