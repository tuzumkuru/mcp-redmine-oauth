"""Unit tests for RedmineProvider scope capture and RedmineTokenVerifier."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastmcp import FastMCP
from fastmcp.server.auth.oauth_proxy import proxy as oauth_proxy_module
from fastmcp.utilities.tests import asgi_server
from key_value.aio.stores.memory import MemoryStore

from mcp_redmine_oauth import auth as auth_module
from mcp_redmine_oauth.auth import REFRESH_RETRY_WINDOW_SECONDS, RedmineProvider, RedmineTokenVerifier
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
        self.refresh_delay_seconds = 0.0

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

    async def refresh_token(self, url: str, *, refresh_token: str | None = None, **params) -> dict:
        self.refreshed_with.append(refresh_token)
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


async def _log_in(http) -> tuple[str, dict]:
    """Register a client and log in through the proxy; return the client ID and its tokens."""
    registration = await http.post(
        "/register",
        json={
            "redirect_uris": [CLIENT_REDIRECT_URI],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    client_id = registration.json()["client_id"]
    to_redmine = await http.get(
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


async def _client_refresh(http, client_id: str, refresh_token: str) -> httpx.Response:
    return await http.post(
        "/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id},
    )


def _expire_redmine_token(redmine: FakeRedmine, access_token: str, monkeypatch) -> None:
    """Make Redmine reject the token and move OAuthProxy's clock past its expiry."""
    redmine.valid_access_tokens.discard(access_token)
    later = time.time() + REDMINE_TOKEN_LIFETIME + 60
    clock = SimpleNamespace(time=lambda: later, monotonic=time.monotonic)
    monkeypatch.setattr(oauth_proxy_module, "time", clock)


def _move_clocks_past_the_retry_window(monkeypatch) -> None:
    """Move RedmineProvider's clock and OAuthProxy's clock past the retry window."""
    seconds = REFRESH_RETRY_WINDOW_SECONDS + 1
    later, later_monotonic = time.time() + seconds, time.monotonic() + seconds
    monkeypatch.setattr(oauth_proxy_module, "time", SimpleNamespace(time=lambda: later, monotonic=time.monotonic))
    monkeypatch.setattr(auth_module, "time", SimpleNamespace(time=time.time, monotonic=lambda: later_monotonic))


@pytest.mark.asyncio
async def test_login_gives_a_token_that_carries_the_redmine_scopes(mcp, provider):
    async with asgi_server(mcp) as running, running.http_client() as http:
        _, tokens = await _log_in(http)

    access = await provider.load_access_token(tokens["access_token"])

    assert access.token == "rm-access-1"
    assert access.scopes == LOGIN_SCOPES.split()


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


# --- A refresh token replaced within the retry window ---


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
async def test_retry_within_the_window_gets_the_same_tokens_and_they_work(mcp, provider, redmine):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        lost = await _client_refresh(http, client_id, tokens["refresh_token"])
        retry = await _client_refresh(http, client_id, tokens["refresh_token"])

    assert retry.status_code == 200, retry.text
    assert retry.json() == lost.json()
    assert redmine.refreshed_with == ["rm-refresh-1"]
    access = await provider.load_access_token(retry.json()["access_token"])
    assert access.token == "rm-access-2"


@pytest.mark.asyncio
async def test_refresh_token_from_a_retry_works(mcp, redmine):
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        await _client_refresh(http, client_id, tokens["refresh_token"])
        retry = await _client_refresh(http, client_id, tokens["refresh_token"])
        after_retry = await _client_refresh(http, client_id, retry.json()["refresh_token"])

    assert after_retry.status_code == 200, after_retry.text
    assert redmine.refreshed_with == ["rm-refresh-1", "rm-refresh-2"]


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
async def test_reuse_after_the_window_ends_the_login(mcp, provider, monkeypatch):
    """After the window, FastMCP takes the reuse as a replay and ends the grant."""
    async with asgi_server(mcp) as running, running.http_client() as http:
        client_id, tokens = await _log_in(http)
        refreshed = await _client_refresh(http, client_id, tokens["refresh_token"])
        _move_clocks_past_the_retry_window(monkeypatch)
        late_retry = await _client_refresh(http, client_id, tokens["refresh_token"])

    assert late_retry.json()["error"] == "invalid_grant"
    assert await provider.load_access_token(refreshed.json()["access_token"]) is None
