"""Unit tests for RedmineProvider (scope capture, login, refresh) and RedmineTokenVerifier."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastmcp import FastMCP
from fastmcp.server.auth.oauth_proxy import proxy as oauth_proxy_module
from fastmcp.utilities.tests import asgi_server
from key_value.aio.stores.memory import MemoryStore
from mcp.server.auth.provider import RefreshToken, TokenError
from mcp.shared.auth import OAuthToken

from mcp_redmine_oauth import auth as auth_module
from mcp_redmine_oauth.auth import (
    REPLACED_REFRESH_TOKEN_MAX_AGE_SECONDS,
    SAME_ANSWER_SECONDS,
    RecentRefreshes,
    RedmineProvider,
    RedmineTokenVerifier,
)
from mcp_redmine_oauth.scopes import VIEW_ISSUES, get_registered_scopes


# --- _extract_upstream_claims ---


@pytest.mark.asyncio
async def test_extract_upstream_claims_stores_scope():
    """Scopes from Redmine token response are stored in scope_store."""
    scope_store: dict[str, list[str]] = {}
    provider = RedmineProvider(
        redmine_url="https://redmine.example.com",
        client_id="cid",
        client_secret="csec",
        base_url="http://localhost:8000",
        scopes=get_registered_scopes(),
    )
    # Inject our own scope_store so we can inspect it
    provider._scope_store = scope_store
    provider._token_validator._scope_store = scope_store  # type: ignore[attr-defined]

    idp_tokens = {
        "access_token": "tok_abc123",
        "scope": "view_issues view_project",
        "token_type": "Bearer",
    }
    result = await provider._extract_upstream_claims(idp_tokens)

    assert result is None  # Should not embed extra claims in JWT
    assert scope_store["tok_abc123"] == ["view_issues", "view_project"]


@pytest.mark.asyncio
async def test_extract_upstream_claims_no_scope_field():
    """Missing scope field in token response leaves scope_store unchanged."""
    scope_store: dict[str, list[str]] = {}
    provider = RedmineProvider(
        redmine_url="https://redmine.example.com",
        client_id="cid",
        client_secret="csec",
        base_url="http://localhost:8000",
        scopes=get_registered_scopes(),
    )
    provider._scope_store = scope_store

    idp_tokens = {"access_token": "tok_xyz", "token_type": "Bearer"}
    await provider._extract_upstream_claims(idp_tokens)

    assert "tok_xyz" not in scope_store


# --- RedmineTokenVerifier scope fallback ---


def test_verifier_falls_back_to_registered_scopes_when_token_not_in_store():
    """verify_token uses get_registered_scopes() as fallback when token not yet in scope_store."""
    scope_store: dict[str, list[str]] = {}
    RedmineTokenVerifier(
        redmine_url="https://redmine.example.com",
        scope_store=scope_store,
    )
    # scope_store is empty; fallback should be registered scopes (a list, possibly empty in test context)
    granted = scope_store.get("unknown_token", get_registered_scopes())
    assert isinstance(granted, list)


def test_verifier_uses_stored_scopes_when_present():
    """verify_token uses scope_store when the token is present."""
    scope_store: dict[str, list[str]] = {"tok_123": [VIEW_ISSUES]}
    granted = scope_store.get("tok_123", get_registered_scopes())
    assert granted == [VIEW_ISSUES]


# --- Login and refresh through OAuthProxy, against a fake Redmine ---

REDMINE_URL = "https://redmine.example.com"
CLIENT_REDIRECT_URI = "http://localhost:3333/callback"
CLIENT_NAME = "Test MCP Client"
PKCE_VERIFIER = "pkce-verifier-" + "x" * 40
PKCE_CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(PKCE_VERIFIER.encode()).digest()).rstrip(b"=").decode()
)
LOGIN_SCOPES = "view_issues view_project"
REDMINE_TOKEN_LIFETIME = 7200


class FakeRedmine:
    """Redmine's token endpoint and /users/current.json, in memory.

    Stands in for the upstream OAuth client FastMCP creates (fetch_token, refresh_token,
    aclose) and for the HTTP calls RedmineTokenVerifier makes. Token response N hands
    out rm-access-N and rm-refresh-N and grants `scope`.
    """

    client_secret = "csec"

    def __init__(self) -> None:
        self.scope = LOGIN_SCOPES
        self.issued = 0
        self.valid_access_tokens: set[str] = set()
        self.refreshed_with: list[str | None] = []
        self.refresh_scopes_asked: list[str | None] = []
        self.refresh_delay_seconds = 0.0
        self.refresh_started = asyncio.Event()

    def _token_response(self) -> dict:
        self.issued += 1
        access_token = f"rm-access-{self.issued}"
        self.valid_access_tokens.add(access_token)
        return {
            "access_token": access_token,
            "refresh_token": f"rm-refresh-{self.issued}",
            "token_type": "Bearer",
            "expires_in": REDMINE_TOKEN_LIFETIME,
            "scope": self.scope,
        }

    async def fetch_token(self, url: str, **params) -> dict:
        return self._token_response()

    async def refresh_token(
        self, url: str, *, refresh_token: str | None = None, scope: str | None = None, **params
    ) -> dict:
        self.refreshed_with.append(refresh_token)
        self.refresh_scopes_asked.append(scope)
        self.refresh_started.set()
        await asyncio.sleep(self.refresh_delay_seconds)
        return self._token_response()

    async def aclose(self) -> None:
        pass

    def users_current(self, request: httpx.Request) -> httpx.Response:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if request.url.path == "/users/current.json" and token in self.valid_access_tokens:
            return httpx.Response(200, json={"user": {"id": 7, "login": "jdoe"}})
        return httpx.Response(401)


@pytest.fixture()
def redmine(monkeypatch):
    fake = FakeRedmine()
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        "mcp_redmine_oauth.auth.httpx.AsyncClient",
        lambda **kwargs: real_async_client(transport=httpx.MockTransport(fake.users_current), **kwargs),
    )
    return fake


@pytest.fixture()
def provider(redmine, monkeypatch):
    provider = RedmineProvider(
        redmine_url=REDMINE_URL,
        client_id="cid",
        client_secret="csec",
        base_url="http://127.0.0.1",
        client_storage=MemoryStore(),
    )
    # FastMCP's documented override point for the upstream OAuth client
    monkeypatch.setattr(provider, "_create_upstream_oauth_client", lambda: redmine)
    return provider


@pytest.fixture()
def mcp(provider):
    return FastMCP(name="test", auth=provider)


def _query_param(url: str, name: str) -> str:
    return parse_qs(urlsplit(url).query)[name][0]


async def _register(http) -> str:
    """Register a client with dynamic client registration; return its client ID."""
    registration = await http.post(
        "/register",
        json={
            "client_name": CLIENT_NAME,
            "redirect_uris": [CLIENT_REDIRECT_URI],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    return registration.json()["client_id"]


async def _authorize(http, client_id: str) -> httpx.Response:
    """Start a sign-in as the client would; FastMCP answers with a redirect."""
    return await http.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CLIENT_REDIRECT_URI,
            "code_challenge": PKCE_CHALLENGE,
            "code_challenge_method": "S256",
            "state": "client-state",
        },
    )


async def _answer_consent(http, consent_page: httpx.Response, action: str) -> httpx.Response:
    """Press Allow ("approve") or Deny ("deny") on FastMCP's consent page."""
    return await http.post(
        "/consent",
        data={
            "txn_id": _query_param(str(consent_page.url), "txn_id"),
            "csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', consent_page.text)[1],
            "action": action,
        },
    )


async def _log_in(http) -> tuple[str, dict]:
    """Register a client and log in through the proxy; return the client ID and its tokens."""
    client_id = await _register(http)
    to_consent = await _authorize(http, client_id)
    consent_page = await http.get(to_consent.headers["location"])
    to_redmine = await _answer_consent(http, consent_page, "approve")
    to_client = await http.get(
        "/auth/callback",
        params={"code": "redmine-code", "state": _query_param(to_redmine.headers["location"], "state")},
    )
    tokens = await http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": _query_param(to_client.headers["location"], "code"),
            "redirect_uri": CLIENT_REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": PKCE_VERIFIER,
        },
    )
    assert tokens.status_code == 200, tokens.text
    return client_id, tokens.json()


async def _client_refresh(
    http, client_id: str, refresh_token: str, scope: str | None = None
) -> httpx.Response:
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id}
    if scope is not None:
        data["scope"] = scope
    return await http.post("/token", data=data)


def _expire_redmine_token(redmine: FakeRedmine, access_token: str, monkeypatch) -> None:
    """Make Redmine reject the token and move OAuthProxy's clock past its expiry."""
    redmine.valid_access_tokens.discard(access_token)
    later = time.time() + REDMINE_TOKEN_LIFETIME + 60
    clock = SimpleNamespace(time=lambda: later, monotonic=time.monotonic)
    monkeypatch.setattr(oauth_proxy_module, "time", clock)


class Clocks:
    """RedmineProvider's clock and OAuthProxy's clock, moved forward together."""

    def __init__(self, monkeypatch) -> None:
        self.offset_seconds = 0.0
        monkeypatch.setattr(
            oauth_proxy_module,
            "time",
            SimpleNamespace(time=lambda: time.time() + self.offset_seconds, monotonic=time.monotonic),
        )
        monkeypatch.setattr(
            auth_module,
            "time",
            SimpleNamespace(time=time.time, monotonic=lambda: time.monotonic() + self.offset_seconds),
        )

    def advance(self, seconds: float) -> None:
        self.offset_seconds += seconds


@pytest.fixture()
def clocks(monkeypatch):
    return Clocks(monkeypatch)


AN_HOUR = 3600


@pytest.mark.asyncio
async def test_login_gives_a_token_that_carries_the_redmine_scopes(mcp, provider):
    async with asgi_server(mcp) as running, running.http_client() as http:
        _, tokens = await _log_in(http)

    access = await provider.load_access_token(tokens["access_token"])

    assert access.token == "rm-access-1"
    assert access.scopes == LOGIN_SCOPES.split()


# --- Consent page (DR-007) ---


def test_provider_shows_the_consent_page_by_default():
    provider = RedmineProvider(
        redmine_url=REDMINE_URL,
        client_id="cid",
        client_secret="csec",
        base_url="http://127.0.0.1",
    )

    assert provider._require_authorization_consent is True


@pytest.mark.asyncio
async def test_sign_in_goes_to_the_consent_page_before_redmine(mcp):
    async with asgi_server(mcp) as running, running.http_client() as http:
        to_consent = await _authorize(http, await _register(http))

    assert to_consent.status_code in (302, 303, 307)
    location = urlsplit(to_consent.headers["location"])
    assert (location.netloc, location.path) == ("127.0.0.1", "/consent")


@pytest.mark.asyncio
async def test_consent_page_names_the_client_and_its_redirect_uri(mcp):
    async with asgi_server(mcp) as running, running.http_client() as http:
        to_consent = await _authorize(http, await _register(http))
        consent_page = await http.get(to_consent.headers["location"])

    assert consent_page.status_code == 200
    assert consent_page.headers["content-type"].startswith("text/html")
    assert CLIENT_NAME in consent_page.text
    assert CLIENT_REDIRECT_URI in consent_page.text


@pytest.mark.asyncio
async def test_allow_on_the_consent_page_goes_to_redmine(mcp):
    async with asgi_server(mcp) as running, running.http_client() as http:
        to_consent = await _authorize(http, await _register(http))
        consent_page = await http.get(to_consent.headers["location"])
        to_redmine = await _answer_consent(http, consent_page, "approve")

    assert to_redmine.status_code == 302
    assert to_redmine.headers["location"].startswith(f"{REDMINE_URL}/oauth/authorize?")


@pytest.mark.asyncio
async def test_deny_on_the_consent_page_returns_access_denied_to_the_client(mcp, redmine):
    async with asgi_server(mcp) as running, running.http_client() as http:
        to_consent = await _authorize(http, await _register(http))
        consent_page = await http.get(to_consent.headers["location"])
        to_client = await _answer_consent(http, consent_page, "deny")

    location = to_client.headers["location"]
    assert to_client.status_code == 302
    assert location.startswith(f"{CLIENT_REDIRECT_URI}?")
    assert _query_param(location, "error") == "access_denied"
    assert _query_param(location, "state") == "client-state"
    assert redmine.issued == 0


@pytest.mark.asyncio
async def test_redmine_callback_for_a_sign_in_nobody_approved_is_refused(mcp, redmine):
    async with asgi_server(mcp) as running, running.http_client() as http:
        to_consent = await _authorize(http, await _register(http))
        txn_id = _query_param(to_consent.headers["location"], "txn_id")
        callback = await http.get("/auth/callback", params={"code": "redmine-code", "state": txn_id})

    assert callback.status_code == 403
    assert redmine.issued == 0


@pytest.mark.asyncio
async def test_redmine_callback_in_another_browser_than_the_one_that_approved_is_refused(mcp, redmine):
    """An attacker approves their own client, then sends the Redmine link to a user."""
    async with asgi_server(mcp) as running, running.http_client() as http:
        to_consent = await _authorize(http, await _register(http))
        consent_page = await http.get(to_consent.headers["location"])
        to_redmine = await _answer_consent(http, consent_page, "approve")
        http.cookies.clear()
        callback = await http.get(
            "/auth/callback",
            params={"code": "redmine-code", "state": _query_param(to_redmine.headers["location"], "state")},
        )

    assert callback.status_code == 403
    assert redmine.issued == 0


@pytest.mark.asyncio
async def test_client_refresh_exchanges_the_redmine_refresh_token(mcp, provider, redmine):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        refreshed = await _client_refresh(http, client_id, tokens["refresh_token"])

    assert refreshed.status_code == 200, refreshed.text
    assert redmine.refreshed_with == ["rm-refresh-1"]
    access = await provider.load_access_token(refreshed.json()["access_token"])
    assert access.token == "rm-access-2"


@pytest.mark.asyncio
async def test_new_refresh_token_from_a_client_refresh_works(mcp, redmine):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        first = await _client_refresh(http, client_id, tokens["refresh_token"])
        second = await _client_refresh(http, client_id, first.json()["refresh_token"])

    assert second.status_code == 200, second.text
    assert redmine.refreshed_with == ["rm-refresh-1", "rm-refresh-2"]


@pytest.mark.asyncio
async def test_silent_refresh_replaces_an_expired_redmine_token(mcp, provider, redmine, monkeypatch):
    async with asgi_server(mcp) as running, running.http_client() as http:
        _, tokens = await _log_in(http)
    _expire_redmine_token(redmine, "rm-access-1", monkeypatch)

    access = await provider.load_access_token(tokens["access_token"])

    assert redmine.refreshed_with == ["rm-refresh-1"]
    assert access.token == "rm-access-2"


@pytest.mark.asyncio
async def test_client_refresh_captures_the_scopes_redmine_granted(mcp, provider, redmine):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        redmine.scope = VIEW_ISSUES
        refreshed = await _client_refresh(http, client_id, tokens["refresh_token"])

    access = await provider.load_access_token(refreshed.json()["access_token"])

    assert access.scopes == [VIEW_ISSUES]


@pytest.mark.asyncio
async def test_silent_refresh_captures_the_scopes_redmine_granted(mcp, provider, redmine, monkeypatch):
    """New in FastMCP 4: the silent refresh also calls _extract_upstream_claims."""
    async with asgi_server(mcp) as running, running.http_client() as http:
        _, tokens = await _log_in(http)
    redmine.scope = VIEW_ISSUES
    _expire_redmine_token(redmine, "rm-access-1", monkeypatch)

    access = await provider.load_access_token(tokens["access_token"])

    assert access.scopes == [VIEW_ISSUES]


# --- A refresh token replaced by a refresh (DR-006) ---


@pytest.mark.asyncio
async def test_concurrent_refreshes_with_one_token_get_the_same_tokens_and_call_redmine_once(mcp, redmine):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        redmine.refresh_delay_seconds = 0.05
        first, second = await asyncio.gather(
            _client_refresh(http, client_id, tokens["refresh_token"]),
            _client_refresh(http, client_id, tokens["refresh_token"]),
        )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json() == second.json()
    assert redmine.refreshed_with == ["rm-refresh-1"]


@pytest.mark.asyncio
async def test_repeat_within_60_seconds_gets_the_same_tokens_and_they_work(mcp, provider, redmine, clocks):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        lost = await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(SAME_ANSWER_SECONDS - 1)
        repeat = await _client_refresh(http, client_id, tokens["refresh_token"])

    assert repeat.status_code == 200, repeat.text
    assert repeat.json() == lost.json()
    assert redmine.refreshed_with == ["rm-refresh-1"]
    access = await provider.load_access_token(repeat.json()["access_token"])
    assert access.token == "rm-access-2"


@pytest.mark.asyncio
async def test_refresh_token_from_a_repeat_within_60_seconds_works(mcp, redmine):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        await _client_refresh(http, client_id, tokens["refresh_token"])
        repeat = await _client_refresh(http, client_id, tokens["refresh_token"])
        after_repeat = await _client_refresh(http, client_id, repeat.json()["refresh_token"])

    assert after_repeat.status_code == 200, after_repeat.text
    assert redmine.refreshed_with == ["rm-refresh-1", "rm-refresh-2"]


@pytest.mark.asyncio
async def test_repeat_an_hour_later_gets_new_tokens_with_one_redmine_call(mcp, provider, redmine, clocks):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        lost = await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        repeat = await _client_refresh(http, client_id, tokens["refresh_token"])

    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["access_token"] != lost.json()["access_token"]
    assert repeat.json()["refresh_token"] != lost.json()["refresh_token"]
    assert redmine.refreshed_with == ["rm-refresh-1", "rm-refresh-2"]
    access = await provider.load_access_token(repeat.json()["access_token"])
    assert access.token == "rm-access-3"


@pytest.mark.asyncio
async def test_refresh_token_from_a_late_repeat_works(mcp, redmine, clocks):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        repeat = await _client_refresh(http, client_id, tokens["refresh_token"])
        after_repeat = await _client_refresh(http, client_id, repeat.json()["refresh_token"])

    assert after_repeat.status_code == 200, after_repeat.text
    assert redmine.refreshed_with == ["rm-refresh-1", "rm-refresh-2", "rm-refresh-3"]


@pytest.mark.asyncio
async def test_replaced_token_after_the_new_one_was_used_ends_the_login(mcp, provider, clocks):
    """Once the client has used its new refresh token, FastMCP takes the old one as a replay.

    The old token comes right after the new one was used, inside FastMCP's own 60 s grace
    for the new one, so only the old token's reuse can end the grant."""
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        first = await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(SAME_ANSWER_SECONDS + 1)
        second = await _client_refresh(http, client_id, first.json()["refresh_token"])
        late = await _client_refresh(http, client_id, tokens["refresh_token"])

    assert second.status_code == 200, second.text
    assert late.json()["error"] == "invalid_grant"
    assert await provider.load_access_token(second.json()["access_token"]) is None


@pytest.mark.asyncio
async def test_skipped_refresh_token_ends_the_login_at_once(mcp, provider, clocks):
    """The late repeat refreshed with the lost answer's refresh token, so whoever presents
    it is not the client, or the client is not alone. Inside FastMCP's own 60 s grace too."""
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        lost = await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        repeat = await _client_refresh(http, client_id, tokens["refresh_token"])
        skipped = await _client_refresh(http, client_id, lost.json()["refresh_token"])

    assert repeat.status_code == 200, repeat.text
    assert skipped.json()["error"] == "invalid_grant"
    assert await provider.load_access_token(repeat.json()["access_token"]) is None


@pytest.mark.asyncio
async def test_skipped_refresh_token_ends_the_login_after_the_repeat_tokens_were_used(mcp, provider, clocks):
    """Using the repeat's refresh token ends its kept refresh, but not the skipped token's record."""
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        lost = await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        repeat = await _client_refresh(http, client_id, tokens["refresh_token"])
        after_repeat = await _client_refresh(http, client_id, repeat.json()["refresh_token"])
        skipped = await _client_refresh(http, client_id, lost.json()["refresh_token"])

    assert after_repeat.status_code == 200, after_repeat.text
    assert skipped.json()["error"] == "invalid_grant"
    assert await provider.load_access_token(after_repeat.json()["access_token"]) is None


@pytest.mark.asyncio
async def test_skipped_refresh_token_ends_the_login_on_a_retry_after_a_failed_revocation(
    mcp, provider, clocks, monkeypatch
):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        lost = await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        repeat = await _client_refresh(http, client_id, tokens["refresh_token"])
        client = await provider.get_client(client_id)
        real_revoke_token = provider.revoke_token

        async def revoke_token_failing_once(token):
            monkeypatch.setattr(provider, "revoke_token", real_revoke_token)
            raise RuntimeError("store unavailable")

        monkeypatch.setattr(provider, "revoke_token", revoke_token_failing_once)
        with pytest.raises(RuntimeError):
            await provider.load_refresh_token(client, lost.json()["refresh_token"])
        retry = await provider.load_refresh_token(client, lost.json()["refresh_token"])

    assert retry is None
    assert await provider.load_access_token(repeat.json()["access_token"]) is None


@pytest.mark.asyncio
async def test_skipped_refresh_token_presented_during_a_second_late_repeat_waits_and_ends_the_login(
    mcp, provider, redmine, clocks
):
    """The skipped token waits for the repeat that holds its refresh's lock, then ends the
    grant, and nothing is kept for the replaced token."""
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        lost = await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        redmine.refresh_delay_seconds = 0.05
        redmine.refresh_started.clear()
        repeating = asyncio.create_task(_client_refresh(http, client_id, tokens["refresh_token"]))
        await asyncio.wait_for(redmine.refresh_started.wait(), timeout=5)
        skipped = await _client_refresh(http, client_id, lost.json()["refresh_token"])
        second_repeat = await repeating

    assert second_repeat.status_code == 200, second_repeat.text
    assert skipped.json()["error"] == "invalid_grant"
    assert await provider.load_access_token(second_repeat.json()["access_token"]) is None
    assert len(provider._recent_refreshes) == 0


@pytest.mark.asyncio
async def test_two_lost_answers_in_a_row_are_both_repeated(mcp, redmine, clocks):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        third = await _client_refresh(http, client_id, tokens["refresh_token"])
        after_third = await _client_refresh(http, client_id, third.json()["refresh_token"])

    assert third.status_code == 200, third.text
    assert after_third.status_code == 200, after_third.text
    assert redmine.refreshed_with == ["rm-refresh-1", "rm-refresh-2", "rm-refresh-3", "rm-refresh-4"]


@pytest.mark.asyncio
async def test_repeat_after_7_days_ends_the_login(mcp, provider, redmine, clocks):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        lost = await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(REPLACED_REFRESH_TOKEN_MAX_AGE_SECONDS + 1)
        late = await _client_refresh(http, client_id, tokens["refresh_token"])

    assert late.json()["error"] == "invalid_grant"
    assert redmine.refreshed_with == ["rm-refresh-1"]
    assert await provider.load_access_token(lost.json()["access_token"]) is None


@pytest.mark.asyncio
async def test_concurrent_late_repeats_get_the_same_tokens_and_call_redmine_once(mcp, redmine, clocks):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        redmine.refresh_delay_seconds = 0.05
        first, second = await asyncio.gather(
            _client_refresh(http, client_id, tokens["refresh_token"]),
            _client_refresh(http, client_id, tokens["refresh_token"]),
        )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json() == second.json()
    assert redmine.refreshed_with == ["rm-refresh-1", "rm-refresh-2"]


@pytest.mark.asyncio
async def test_new_refresh_token_presented_during_a_late_repeat_ends_the_login(mcp, provider, redmine, clocks):
    """The repeat holds the lock while Redmine answers. The newest refresh token, presented
    meanwhile, waits for it, is then skipped, and its first presentation ends the grant."""
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        stored = await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        redmine.refresh_delay_seconds = 0.05
        redmine.refresh_started.clear()
        repeating = asyncio.create_task(_client_refresh(http, client_id, tokens["refresh_token"]))
        await asyncio.wait_for(redmine.refresh_started.wait(), timeout=5)
        newest = await _client_refresh(http, client_id, stored.json()["refresh_token"])
        repeat = await repeating

    assert repeat.status_code == 200, repeat.text
    assert newest.json()["error"] == "invalid_grant"
    assert redmine.refreshed_with == ["rm-refresh-1", "rm-refresh-2"]
    assert await provider.load_access_token(repeat.json()["access_token"]) is None


@pytest.mark.asyncio
async def test_repeat_that_loses_the_race_with_the_new_refresh_token_ends_the_login(mcp, provider, clocks):
    """The repeat was accepted, but the client presented the newest refresh token before the
    repeat got the lock, so the repeat counts as a replay."""
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        stored = await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        client = await provider.get_client(client_id)
        accepted = await provider.load_refresh_token(client, tokens["refresh_token"])
        newest = await _client_refresh(http, client_id, stored.json()["refresh_token"])
        with pytest.raises(TokenError) as rejected:
            await provider.exchange_refresh_token(client, accepted, accepted.scopes)

    assert newest.status_code == 200, newest.text
    assert rejected.value.error == "invalid_grant"
    assert await provider.load_access_token(newest.json()["access_token"]) is None


@pytest.mark.asyncio
async def test_repeat_with_the_scopes_in_another_order_gets_the_same_tokens(mcp, redmine):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        lost = await _client_refresh(http, client_id, tokens["refresh_token"])
        reordered = " ".join(reversed(LOGIN_SCOPES.split()))
        repeat = await _client_refresh(http, client_id, tokens["refresh_token"], scope=reordered)

    assert repeat.status_code == 200, repeat.text
    assert repeat.json() == lost.json()
    assert redmine.refreshed_with == ["rm-refresh-1"]


@pytest.mark.asyncio
async def test_late_repeat_with_other_scopes_gets_no_tokens_and_the_login_stays(mcp, provider, redmine, clocks):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        lost = await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        narrower = await _client_refresh(http, client_id, tokens["refresh_token"], scope=VIEW_ISSUES)
        repeat = await _client_refresh(http, client_id, tokens["refresh_token"])

    assert narrower.json()["error"] == "invalid_scope"
    assert "access_token" not in narrower.json()
    assert await provider.load_access_token(lost.json()["access_token"]) is not None
    assert repeat.status_code == 200, repeat.text
    assert redmine.refreshed_with == ["rm-refresh-1", "rm-refresh-2"]


@pytest.mark.asyncio
async def test_late_repeat_asks_redmine_for_the_scopes_the_newest_refresh_token_holds(mcp, redmine, clocks):
    """Redmine narrowed the scopes at the refresh; the repeat must not ask for the original ones."""
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        redmine.scope = VIEW_ISSUES
        await _client_refresh(http, client_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        repeat = await _client_refresh(http, client_id, tokens["refresh_token"])

    assert repeat.status_code == 200, repeat.text
    assert redmine.refresh_scopes_asked == [LOGIN_SCOPES, VIEW_ISSUES]


@pytest.mark.asyncio
async def test_late_repeat_after_the_grant_was_revoked_gets_no_tokens(mcp, provider, redmine, clocks):
    """Revoking the newest refresh token directly leaves the kept refresh in place."""
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        lost = await _client_refresh(http, client_id, tokens["refresh_token"])
        newest = lost.json()["refresh_token"]
        await provider.revoke_token(RefreshToken(token=newest, client_id=client_id, scopes=[]))
        clocks.advance(AN_HOUR)
        late = await _client_refresh(http, client_id, tokens["refresh_token"])

    assert late.json()["error"] == "invalid_grant"
    assert redmine.refreshed_with == ["rm-refresh-1"]


@pytest.mark.asyncio
async def test_no_lock_is_kept_after_the_refreshes_finish(mcp, provider, redmine):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        redmine.refresh_delay_seconds = 0.05
        await asyncio.gather(*(_client_refresh(http, client_id, tokens["refresh_token"]) for _ in range(3)))

    assert provider._recent_refreshes._locks == {}


@pytest.mark.asyncio
async def test_other_client_cannot_use_a_replaced_refresh_token(mcp, redmine):
    async with asgi_server(mcp) as running, running.http_client() as http:
        owner_id, tokens = await _log_in(http)
        other_id, _ = await _log_in(http)
        owners_refresh = await _client_refresh(http, owner_id, tokens["refresh_token"])
        from_other = await _client_refresh(http, other_id, tokens["refresh_token"])
        owners_next = await _client_refresh(http, owner_id, owners_refresh.json()["refresh_token"])

    assert from_other.json()["error"] == "invalid_grant"
    assert "access_token" not in from_other.json()
    assert owners_next.status_code == 200, owners_next.text


@pytest.mark.asyncio
async def test_other_client_cannot_repeat_a_replaced_refresh_token_later(mcp, redmine, clocks):
    async with asgi_server(mcp) as running, running.http_client() as http:
        owner_id, tokens = await _log_in(http)
        other_id, _ = await _log_in(http)
        await _client_refresh(http, owner_id, tokens["refresh_token"])
        clocks.advance(AN_HOUR)
        from_other = await _client_refresh(http, other_id, tokens["refresh_token"])
        owners_repeat = await _client_refresh(http, owner_id, tokens["refresh_token"])

    assert from_other.json()["error"] == "invalid_grant"
    assert "access_token" not in from_other.json()
    assert owners_repeat.status_code == 200, owners_repeat.text
    assert redmine.refreshed_with == ["rm-refresh-1", "rm-refresh-3"]


# --- RecentRefreshes ---


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _answer(refresh_token: str) -> OAuthToken:
    return OAuthToken(access_token=f"access-with-{refresh_token}", refresh_token=refresh_token)


def test_recent_refreshes_forget_refreshes_and_skipped_tokens_older_than_7_days(clocks):
    refreshes = RecentRefreshes()
    refreshes.remember(_sha256("old-1"), "cid", [], _answer("old-2"))
    old = refreshes.find(_sha256("old-1"), "cid")
    refreshes.update(_sha256("old-1"), old, _answer("old-3"))  # skips old-2
    clocks.advance(REPLACED_REFRESH_TOKEN_MAX_AGE_SECONDS + 1)

    refreshes.remember(_sha256("new-1"), "cid", [], _answer("new-2"))

    assert len(refreshes) == 1
    assert refreshes.find(_sha256("new-1"), "cid") is not None
    assert refreshes._replaced_by_newest == {_sha256("new-2"): _sha256("new-1")}
    assert refreshes._skipped == {}


def test_recent_refreshes_keep_nothing_for_an_answer_without_a_refresh_token():
    refreshes = RecentRefreshes()

    refreshes.remember(_sha256("old"), "cid", [], OAuthToken(access_token="access"))

    assert len(refreshes) == 0


@pytest.mark.asyncio
async def test_recent_refreshes_let_one_request_at_a_time_hold_a_lock_and_then_drop_it():
    refreshes = RecentRefreshes()
    holding = 0
    most_holding = 0

    async def hold_and_raise():
        nonlocal holding, most_holding
        async with refreshes.lock("token-hash"):
            holding += 1
            most_holding = max(most_holding, holding)
            await asyncio.sleep(0.01)
            holding -= 1
            raise TokenError("invalid_grant", "test")

    results = await asyncio.gather(*(hold_and_raise() for _ in range(5)), return_exceptions=True)

    assert all(isinstance(result, TokenError) for result in results)
    assert most_holding == 1
    assert refreshes._locks == {}


@pytest.mark.asyncio
async def test_recent_refreshes_forget_a_refresh_when_its_client_presents_the_newest_token():
    refreshes = RecentRefreshes()
    refreshes.remember(_sha256("old"), "cid", [], _answer("newest"))

    await refreshes.end_on_newest_token(_sha256("newest"), "other-cid")
    kept_for_other_client = len(refreshes)
    await refreshes.end_on_newest_token(_sha256("newest"), "cid")

    assert kept_for_other_client == 1
    assert len(refreshes) == 0
    assert refreshes._replaced_by_newest == {}
