"""Redmine OAuth provider for FastMCP.

Bridges FastMCP's OAuthProxy to Redmine 6.1's native OAuth 2.0 provider.
Redmine issues opaque tokens (not JWTs), so we verify them by calling
Redmine's /users/current.json endpoint.

Granted scopes are captured from the token-exchange response via
_extract_upstream_claims and stored in a shared scope_store, so that
verify_token can populate AccessToken.scopes with real values.

A refresh token that was just replaced gets the same answer again for a short
time (RecentRefreshes), so a client that lost the answer to its refresh is not
logged out.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass
from typing import Any

import httpx
from key_value.aio.protocols import AsyncKeyValue
from mcp.server.auth.provider import RefreshToken
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl

from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.utilities.logging import get_logger

from mcp_redmine_oauth.scopes import get_registered_scopes

logger = get_logger(__name__)

# How long a replaced refresh token still gets the answer its refresh was given.
# It must not exceed FastMCP's own grace period (_REFRESH_REUSE_GRACE_SECONDS, 60 s
# in fastmcp/server/auth/oauth_proxy/proxy.py, 4.2.7): after that, FastMCP's
# load_refresh_token ends the grant before RedmineProvider can answer.
REFRESH_RETRY_WINDOW_SECONDS = 60.0


class RedmineTokenVerifier(TokenVerifier):
    """Verify Redmine OAuth tokens by calling /users/current.json."""

    def __init__(
        self,
        *,
        redmine_url: str,
        timeout_seconds: int = 10,
        scope_store: dict[str, list[str]],
    ):
        super().__init__()
        self.redmine_url = redmine_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._scope_store = scope_store

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.get(
                    f"{self.redmine_url}/users/current.json",
                    headers={"Authorization": f"Bearer {token}"},
                )

                if response.status_code != 200:
                    logger.debug(
                        "Redmine token verification failed: %d",
                        response.status_code,
                    )
                    return None

                data = response.json()
                user = data.get("user", {})

                # Use scopes captured during token exchange; fall back to all registered scopes
                # (covers token-refresh case where _extract_upstream_claims wasn't called)
                granted_scopes = self._scope_store.get(token, get_registered_scopes())

                return AccessToken(
                    token=token,
                    client_id=str(user.get("id", "unknown")),
                    scopes=granted_scopes,
                    expires_at=None,
                    claims={
                        "sub": str(user.get("id")),
                        "login": user.get("login"),
                        "firstname": user.get("firstname"),
                        "lastname": user.get("lastname"),
                        "mail": user.get("mail"),
                    },
                )

        except httpx.RequestError as e:
            logger.debug("Failed to verify Redmine token: %s", e)
            return None


class RedmineProvider(OAuthProxy):
    """OAuth provider connecting FastMCP to a Redmine 6.1+ instance.

    Usage:
        auth = RedmineProvider(
            redmine_url="https://redmine.example.com",
            client_id="your-client-id",
            client_secret="your-client-secret",
            base_url="http://localhost:8000",
        )
        mcp = FastMCP("Redmine MCP", auth=auth)
    """

    def __init__(
        self,
        *,
        redmine_url: str,
        client_id: str,
        client_secret: str,
        base_url: AnyHttpUrl | str,
        scopes: list[str] | None = None,
        redirect_path: str | None = None,
        allowed_client_redirect_uris: list[str] | None = None,
        client_storage: AsyncKeyValue | None = None,
        jwt_signing_key: str | bytes | None = None,
        require_authorization_consent: bool = False,
    ):
        redmine_url = redmine_url.rstrip("/")

        self._scope_store: dict[str, list[str]] = {}
        self._recent_refreshes = RecentRefreshes()
        token_verifier = RedmineTokenVerifier(
            redmine_url=redmine_url,
            scope_store=self._scope_store,
        )

        extra_authorize_params = {"scope": " ".join(scopes)} if scopes else {}

        super().__init__(
            upstream_authorization_endpoint=f"{redmine_url}/oauth/authorize",
            upstream_token_endpoint=f"{redmine_url}/oauth/token",
            upstream_client_id=client_id,
            upstream_client_secret=client_secret,
            token_verifier=token_verifier,
            base_url=base_url,
            issuer_url=base_url,
            redirect_path=redirect_path,
            allowed_client_redirect_uris=allowed_client_redirect_uris,
            client_storage=client_storage,
            jwt_signing_key=jwt_signing_key,
            require_authorization_consent=require_authorization_consent,
            extra_authorize_params=extra_authorize_params,
        )

        logger.debug(
            "Initialized Redmine OAuth provider for %s", redmine_url
        )

    async def _extract_upstream_claims(
        self, idp_tokens: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Capture granted scopes from Redmine's token-exchange response."""
        access_token = idp_tokens.get("access_token", "")
        scope_str = idp_tokens.get("scope", "")
        if access_token and scope_str:
            self._scope_store[access_token] = scope_str.split()
            logger.debug(
                "Captured scopes for token …%s: %s", access_token[-6:], scope_str
            )
        return None  # Don't embed extra claims in the FastMCP JWT

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        """Accept a refresh token this client replaced within the retry window.

        FastMCP rejects such a token, so a client that lost the answer to its
        refresh would have to log in again. Any other token goes to FastMCP.
        """
        refresh = self._recent_refreshes.find(_hash_token(refresh_token), client.client_id)
        if refresh is None:
            return await super().load_refresh_token(client, refresh_token)
        return RefreshToken(token=refresh_token, client_id=refresh.client_id, scopes=refresh.scopes)

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        """Refresh through FastMCP once per refresh token; repeat its answer within the window.

        The lock makes concurrent refreshes with one token wait for the first, so they
        all get its answer and Redmine is called once.
        """
        token_hash = _hash_token(refresh_token.token)
        async with self._recent_refreshes.lock(token_hash):
            refresh = self._recent_refreshes.find(token_hash, client.client_id)
            if refresh is not None and refresh.scopes == scopes:
                logger.info(
                    "Refresh token reused within %d s by client=%s; returning the same tokens",
                    REFRESH_RETRY_WINDOW_SECONDS,
                    client.client_id,
                )
                return refresh.answer
            answer = await super().exchange_refresh_token(client, refresh_token, scopes)
            self._recent_refreshes.remember(token_hash, client.client_id, scopes, answer)
            return answer


@dataclass(frozen=True)
class CompletedRefresh:
    """A refresh FastMCP made: who asked, for which scopes, and the tokens it returned."""

    client_id: str
    scopes: list[str]
    answer: OAuthToken
    finished_at: float  # time.monotonic()


class RecentRefreshes:
    """The refreshes of the last REFRESH_RETRY_WINDOW_SECONDS, keyed by the hash of the
    refresh token each one used, with one lock per token.

    Kept in process memory only: the answers are live bearer tokens, so they never go
    to the login store. They are lost on restart, and a second replica would not see
    them.
    """

    def __init__(self) -> None:
        self._by_token_hash: dict[str, CompletedRefresh] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def lock(self, token_hash: str) -> asyncio.Lock:
        return self._locks.setdefault(token_hash, asyncio.Lock())

    def find(self, token_hash: str, client_id: str) -> CompletedRefresh | None:
        """The refresh made with this token by this client within the window, if any."""
        refresh = self._by_token_hash.get(token_hash)
        if refresh is None or refresh.client_id != client_id:
            return None
        if time.monotonic() - refresh.finished_at > REFRESH_RETRY_WINDOW_SECONDS:
            return None
        return refresh

    def remember(
        self, token_hash: str, client_id: str, scopes: list[str], answer: OAuthToken
    ) -> None:
        now = time.monotonic()
        self._forget_expired(now)
        self._by_token_hash[token_hash] = CompletedRefresh(client_id, list(scopes), answer, now)

    def _forget_expired(self, now: float) -> None:
        self._by_token_hash = {
            token_hash: refresh
            for token_hash, refresh in self._by_token_hash.items()
            if now - refresh.finished_at <= REFRESH_RETRY_WINDOW_SECONDS
        }
        # A lock is kept while it is held or its token is still remembered. The lock of
        # a refresh that failed goes too; at worst a late caller then meets FastMCP's
        # own one-time check, which rejects it.
        self._locks = {
            token_hash: lock
            for token_hash, lock in self._locks.items()
            if lock.locked() or token_hash in self._by_token_hash
        }


def _hash_token(token: str) -> str:
    """SHA-256 of a token, as FastMCP keys its refresh tokens; the token itself is not kept."""
    return hashlib.sha256(token.encode()).hexdigest()
