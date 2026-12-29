"""Redmine OAuth provider for FastMCP.

Bridges FastMCP's OAuthProxy to Redmine 6.1's native OAuth 2.0 provider.
Redmine issues opaque tokens (not JWTs), so we verify them by calling
Redmine's /users/current.json endpoint.

Granted scopes are captured from the token-exchange response via
_extract_upstream_claims and stored in a shared scope_store, so that
verify_token can populate AccessToken.scopes with real values.

A replaced refresh token keeps working until the client presents the newest
refresh token issued for it, for at most 7 days (RecentRefreshes, DR-006), so a
client that lost the answer to its refresh is not logged out.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass, replace
from typing import Any, Literal

import httpx
from key_value.aio.protocols import AsyncKeyValue
from mcp.server.auth.provider import RefreshToken, TokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl

from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.utilities.logging import get_logger

from mcp_redmine_oauth.scopes import get_registered_scopes

logger = get_logger(__name__)

# A repeat this soon after a refresh gets the answer that refresh gave. Concurrent
# refreshes with one token then all get the same tokens, and none skips the refresh
# token another has just received (DR-006).
SAME_ANSWER_SECONDS = 60.0

# How long a replaced refresh token keeps working at most, counted from the refresh
# that replaced it, while its client has not presented the newest refresh token
# (DR-006). After that the token goes to FastMCP, which ends the grant.
REPLACED_REFRESH_TOKEN_MAX_AGE_SECONDS = 7 * 24 * 3600.0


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
        require_authorization_consent: bool | Literal["remember"] = True,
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
            logger.debug("Captured scopes: %s", scope_str)
        return None  # Don't embed extra claims in the FastMCP JWT

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        """Accept a refresh token this client replaced, while RecentRefreshes keeps its refresh.

        FastMCP rejects such a token, so a client that lost the answer to its refresh
        would have to log in again. The newest refresh token of a kept refresh ends it,
        so from then on the replaced token goes to FastMCP, which ends the grant. A
        refresh token that a late repeat skipped ends the grant at once. Any other token
        goes to FastMCP.
        """
        token_hash = _hash_token(refresh_token)
        await self._recent_refreshes.end_on_newest_token(token_hash, client.client_id)
        replaced_hash = self._recent_refreshes.skipped_by(token_hash, client.client_id)
        if replaced_hash is not None:
            # Whoever presents it got it from an answer the client lost, but a late repeat
            # with the old token has since refreshed with it: one of the two is not the
            # client. The skipped record goes only once the grant has ended, so a retry
            # after a failed revocation still ends it. This method never runs under one
            # of these locks, so taking the entry's lock here cannot deadlock.
            async with self._recent_refreshes.lock(replaced_hash):
                await self._end_grant_on_replay(
                    client, RefreshToken(token=refresh_token, client_id=client.client_id, scopes=[])
                )
                self._recent_refreshes.end_after_skipped_token(token_hash)
            return None
        refresh = self._recent_refreshes.find(token_hash, client.client_id)
        if refresh is None:
            return await super().load_refresh_token(client, refresh_token)
        return ReplacedRefreshToken(
            token=refresh_token, client_id=refresh.client_id, scopes=refresh.scopes
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        """Refresh through FastMCP, and answer a repeat with a replaced refresh token.

        Each refresh token has a lock. Concurrent refreshes with one token wait for the
        first, so they all get its answer and Redmine is called once. A kept refresh
        changes only under the lock of its replaced token, which load_refresh_token
        also takes when the newest or a skipped refresh token ends it.
        """
        token_hash = _hash_token(refresh_token.token)
        async with self._recent_refreshes.lock(token_hash):
            refresh = self._recent_refreshes.find(token_hash, client.client_id)
            if refresh is not None:
                if set(scopes) != set(refresh.scopes):
                    # DR-006 only asks that such a repeat gets no tokens; the grant stays.
                    raise TokenError("invalid_scope", "A repeat must ask for the same scopes")
                return await self._answer_repeat(client, token_hash, refresh)
            if isinstance(refresh_token, ReplacedRefreshToken):
                # Its refresh ended while this request waited for the lock: the client
                # presented the newest refresh token first. FastMCP's reuse check also
                # runs, because it finds the grant through its rotation record, which
                # covers a token from FastMCP 3.x that revoke_token cannot resolve.
                await super().load_refresh_token(client, refresh_token.token)
                await self._end_grant_on_replay(client, refresh_token)
                raise TokenError("invalid_grant", "Refresh token was already replaced")
            answer = await super().exchange_refresh_token(client, refresh_token, scopes)
            self._recent_refreshes.remember(token_hash, client.client_id, scopes, answer)
            return answer

    async def _answer_repeat(
        self, client: OAuthClientInformationFull, token_hash: str, refresh: CompletedRefresh
    ) -> OAuthToken:
        """Give a repeat the stored answer soon after the refresh, and a fresh pair later.

        The fresh pair comes from refreshing with the newest refresh token through
        FastMCP. That token is then skipped: if it was not lost after all, its holder's
        next use of it ends the grant.
        """
        if refresh.answered_within(SAME_ANSWER_SECONDS):
            logger.info(
                "Refresh token repeated within %d s by client=%s; returning the same tokens",
                SAME_ANSWER_SECONDS,
                client.client_id,
            )
            return refresh.answer
        newest = await super().load_refresh_token(client, refresh.newest_refresh_token)
        if newest is None:
            self._recent_refreshes.forget(token_hash)
            raise TokenError("invalid_grant", "Refresh token is no longer valid")
        # The scopes the newest refresh token holds, as if the client had presented it.
        answer = await super().exchange_refresh_token(client, newest, newest.scopes)
        self._recent_refreshes.update(token_hash, refresh, answer)
        logger.info(
            "Refresh token repeated over %d s after its refresh by client=%s; issued new tokens",
            SAME_ANSWER_SECONDS,
            client.client_id,
        )
        return answer

    async def _end_grant_on_replay(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken
    ) -> None:
        """End the grant of a replaced refresh token that must not be used again.

        FastMCP's own reuse check only rejects a token replaced less than
        _REFRESH_REUSE_GRACE_SECONDS (60 s in 4.2.7) ago, so the grant is ended here
        through revoke_token. Revoking a refresh token ends its grant, so the access and
        refresh tokens issued from it stop working; the token names its grant in a
        signed claim, which still holds after the token was replaced.
        """
        logger.warning(
            "Replaced refresh token presented again by client=%s; ending its grant",
            client.client_id,
        )
        await self.revoke_token(refresh_token)


class ReplacedRefreshToken(RefreshToken):
    """A refresh token FastMCP has replaced, accepted because RecentRefreshes keeps its refresh."""


@dataclass(frozen=True)
class CompletedRefresh:
    """A refresh FastMCP made, and the newest tokens issued for the refresh token it replaced."""

    client_id: str
    scopes: list[str]
    answer: OAuthToken
    newest_refresh_token: str  # answer.refresh_token
    answered_at: float  # time.monotonic() when `answer` was issued
    replaced_at: float  # time.monotonic() when the refresh token was replaced

    def answered_within(self, seconds: float) -> bool:
        return time.monotonic() - self.answered_at <= seconds

    def is_older_than(self, seconds: float, now: float) -> bool:
        return now - self.replaced_at > seconds


@dataclass(frozen=True)
class SkippedRefreshToken:
    """A newest refresh token that a late repeat refreshed with, so its holder never used it."""

    client_id: str
    replaced_hash: str  # the replaced token whose repeat skipped it
    skipped_at: float  # time.monotonic()


class TokenLock:
    """The lock of one token, registered in `locks` while a request holds or waits for it.

    A plain class, not contextlib.asynccontextmanager, which sets __traceback__ on an
    exception passing through it and so fails on the frozen TokenError.
    """

    def __init__(self, locks: dict[str, tuple[asyncio.Lock, int]], token_hash: str) -> None:
        self._locks = locks
        self._token_hash = token_hash

    async def __aenter__(self) -> None:
        lock, users = self._locks.get(self._token_hash, (asyncio.Lock(), 0))
        self._locks[self._token_hash] = (lock, users + 1)
        try:
            await lock.acquire()
        except BaseException:
            self._leave()
            raise

    async def __aexit__(self, *exc_info: object) -> None:
        self._locks[self._token_hash][0].release()
        self._leave()

    def _leave(self) -> None:
        lock, users = self._locks[self._token_hash]
        if users == 1:
            del self._locks[self._token_hash]
        else:
            self._locks[self._token_hash] = (lock, users - 1)


class RecentRefreshes:
    """The refreshes whose replaced refresh token still works, keyed by the hash of that
    token, the refresh tokens late repeats skipped, and one lock per token.

    An entry ends when its client presents the newest refresh token issued for it, or
    REPLACED_REFRESH_TOKEN_MAX_AGE_SECONDS after the refresh. A skipped token is kept
    as long. Kept in process memory only: the answers are live bearer tokens, so they
    never go to the login store. They are lost on restart, and a second replica would
    not see them.
    """

    def __init__(self) -> None:
        self._by_token_hash: dict[str, CompletedRefresh] = {}
        self._replaced_by_newest: dict[str, str] = {}  # newest token hash -> replaced token hash
        self._skipped: dict[str, SkippedRefreshToken] = {}  # keyed by token hash
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}  # lock and its users

    def __len__(self) -> int:
        return len(self._by_token_hash)

    def lock(self, token_hash: str) -> TokenLock:
        return TokenLock(self._locks, token_hash)

    def find(self, token_hash: str, client_id: str) -> CompletedRefresh | None:
        """The kept refresh that replaced this client's token, if the token still works."""
        refresh = self._by_token_hash.get(token_hash)
        if refresh is None or refresh.client_id != client_id:
            return None
        if refresh.is_older_than(REPLACED_REFRESH_TOKEN_MAX_AGE_SECONDS, time.monotonic()):
            return None
        return refresh

    def skipped_by(self, token_hash: str, client_id: str) -> str | None:
        """The hash of the replaced token whose late repeat skipped this client's token, if any."""
        skipped = self._skipped.get(token_hash)
        if skipped is None or skipped.client_id != client_id:
            return None
        if time.monotonic() - skipped.skipped_at > REPLACED_REFRESH_TOKEN_MAX_AGE_SECONDS:
            return None
        return skipped.replaced_hash

    def remember(
        self, token_hash: str, client_id: str, scopes: list[str], answer: OAuthToken
    ) -> None:
        """Keep a refresh that replaced the token with this hash."""
        now = time.monotonic()
        self._forget_expired(now)
        if answer.refresh_token is None:
            return  # FastMCP 4.2.7 always issues one; without it, a repeat cannot be answered
        self._store(
            token_hash,
            CompletedRefresh(client_id, list(scopes), answer, answer.refresh_token, now, now),
        )

    def update(self, token_hash: str, refresh: CompletedRefresh, answer: OAuthToken) -> None:
        """Record the tokens a later repeat got; they are now the newest, and the previous
        newest refresh token is skipped. The age cap stays."""
        now = time.monotonic()
        self.forget(token_hash)
        self._skipped[_hash_token(refresh.newest_refresh_token)] = SkippedRefreshToken(
            refresh.client_id, token_hash, now
        )
        if answer.refresh_token is None:
            return  # as in remember
        self._store(
            token_hash,
            replace(
                refresh, answer=answer, newest_refresh_token=answer.refresh_token, answered_at=now
            ),
        )

    def forget(self, token_hash: str) -> None:
        refresh = self._by_token_hash.pop(token_hash, None)
        if refresh is not None:
            self._replaced_by_newest.pop(_hash_token(refresh.newest_refresh_token), None)

    def end_after_skipped_token(self, token_hash: str) -> None:
        """Forget a skipped token that was presented, and the refresh whose repeat skipped it.

        The caller holds the lock of that refresh's replaced token."""
        skipped = self._skipped.pop(token_hash, None)
        if skipped is not None:
            self.forget(skipped.replaced_hash)

    async def end_on_newest_token(self, token_hash: str, client_id: str) -> None:
        """End the kept refresh whose newest refresh token this is, if its client presents it.

        Takes the lock of the replaced token, so it waits for a late repeat in progress.
        That repeat skips this token, which then ends the grant (see load_refresh_token).
        A repeat that comes after this finds no entry and goes to FastMCP.
        """
        replaced_hash = self._replaced_by_newest.get(token_hash)
        if replaced_hash is None:
            return
        async with self.lock(replaced_hash):
            refresh = self._by_token_hash.get(replaced_hash)
            is_still_newest = self._replaced_by_newest.get(token_hash) == replaced_hash
            if refresh is not None and is_still_newest and refresh.client_id == client_id:
                self.forget(replaced_hash)

    def _store(self, token_hash: str, refresh: CompletedRefresh) -> None:
        self.forget(token_hash)
        self._by_token_hash[token_hash] = refresh
        self._replaced_by_newest[_hash_token(refresh.newest_refresh_token)] = token_hash

    def _forget_expired(self, now: float) -> None:
        for token_hash, refresh in list(self._by_token_hash.items()):
            if refresh.is_older_than(REPLACED_REFRESH_TOKEN_MAX_AGE_SECONDS, now):
                self.forget(token_hash)
        self._skipped = {
            token_hash: skipped
            for token_hash, skipped in self._skipped.items()
            if now - skipped.skipped_at <= REPLACED_REFRESH_TOKEN_MAX_AGE_SECONDS
        }


def _hash_token(token: str) -> str:
    """SHA-256 of a token, as FastMCP keys its refresh tokens; the token itself is not kept."""
    return hashlib.sha256(token.encode()).hexdigest()
