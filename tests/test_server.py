"""Tests for the server as a whole: what it registers, which MCP protocol versions it
serves, and how it uses the login signing key setting.

The HTTP app runs in-process (FastMCP's asgi_server, no socket). The provider's token
check is stubbed, so no Redmine is needed.
"""

from __future__ import annotations

import importlib
import json
import sys
from unittest.mock import patch

import fastmcp
import pytest
from fastmcp.server.auth import AccessToken
from fastmcp.utilities.tests import asgi_server
from fastmcp.utilities.version_check import check_for_newer_version

from mcp_redmine_oauth.auth import RedmineProvider
from mcp_redmine_oauth.scopes import VIEW_ISSUES

TOOLS = {
    "create_issue",
    "create_project",
    "draft_issue_update",
    "draft_new_issue",
    "draft_new_project",
    "get_issue_details",
    "get_issue_relations",
    "get_project_details",
    "get_project_versions",
    "get_wiki_page",
    "list_issues",
    "list_time_entries",
    "rename_wiki_page",
    "search_issues",
    "update_issue",
    "update_project",
    "update_wiki_page",
}
RESOURCES = {
    "redmine://enumerations/priorities",
    "redmine://issue-statuses",
    "redmine://projects/active",
    "redmine://trackers",
    "redmine://users/me",
}
PROMPTS = {"draft_bug_report", "summarize_ticket"}
OAUTH_ROUTES = {
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-protected-resource/mcp",
    "/authorize",
    "/token",
    "/register",
    "/auth/callback",
    "/consent",
}

HANDSHAKE_VERSIONS = ["2025-03-26", "2025-06-18", "2025-11-25"]
SESSIONLESS_VERSION = "2026-07-28"

GOOD_TOKEN = "good-token"
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


@pytest.fixture(scope="module")
def server():
    """Import server.py once with dummy settings and no .env file."""
    with pytest.MonkeyPatch.context() as mp, patch("dotenv.load_dotenv"):
        mp.setenv("REDMINE_URL", "https://redmine.example.com")
        mp.setenv("REDMINE_CLIENT_ID", "cid")
        mp.setenv("REDMINE_CLIENT_SECRET", "csec")
        mp.setenv("MCP_BASE_URL", "http://127.0.0.1")
        mp.delenv("REDMINE_SCOPES", raising=False)
        mp.delenv("MCP_JWT_SIGNING_KEY", raising=False)
        mp.delenv("MCP_CONSENT_SCREEN", raising=False)
        return importlib.import_module("mcp_redmine_oauth.server")


@pytest.fixture()
def logged_in(server, monkeypatch):
    """Accept GOOD_TOKEN as a login holding only VIEW_ISSUES."""

    async def load_access_token(token: str) -> AccessToken | None:
        if token != GOOD_TOKEN:
            return None
        return AccessToken(
            token="redmine-token", client_id="u1", scopes=[VIEW_ISSUES], expires_at=None
        )

    monkeypatch.setattr(server.auth, "load_access_token", load_access_token)
    return server


def _rpc(request_id: int, method: str, params: dict | None = None) -> dict:
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _initialize(version: str) -> dict:
    params = {
        "protocolVersion": version,
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    }
    return _rpc(1, "initialize", params)


INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def _result(response) -> dict:
    """Return the JSON-RPC result from a JSON or an SSE response."""
    if "text/event-stream" in response.headers.get("content-type", ""):
        data = [line[5:].strip() for line in response.text.splitlines() if line.startswith("data:")]
        return json.loads(data[-1])["result"]
    return response.json()["result"]


# --- Server start ---


@pytest.mark.asyncio
async def test_server_registers_all_tools(server):
    assert {t.name for t in await server.mcp.list_tools()} == TOOLS


@pytest.mark.asyncio
async def test_server_registers_all_resources(server):
    assert {str(r.uri) for r in await server.mcp.list_resources()} == RESOURCES


@pytest.mark.asyncio
async def test_server_registers_all_prompts(server):
    assert {p.name for p in await server.mcp.list_prompts()} == PROMPTS


def test_server_shows_the_consent_page_at_every_sign_in(server):
    """DR-007: with MCP_CONSENT_SCREEN unset, the consent page is on."""
    assert server.auth._require_authorization_consent is True


def test_http_app_serves_mcp_and_oauth_routes(server):
    app = server.mcp.http_app(transport="streamable-http")
    paths = {getattr(route, "path", None) for route in app.routes}
    assert OAUTH_ROUTES | {"/mcp"} <= paths


# --- Protocol versions ---


@pytest.mark.asyncio
async def test_request_without_token_is_refused_with_resource_metadata(server):
    async with asgi_server(server.mcp, transport="streamable-http") as running:
        async with running.http_client() as http:
            response = await http.post("/mcp", headers=MCP_HEADERS, json=_initialize("2025-06-18"))
    assert response.status_code == 401
    assert "/.well-known/oauth-protected-resource/mcp" in response.headers["www-authenticate"]


@pytest.mark.asyncio
@pytest.mark.parametrize("version", HANDSHAKE_VERSIONS)
async def test_handshake_client_gets_its_version_and_lists_tools(logged_in, version):
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {GOOD_TOKEN}"}
    async with asgi_server(logged_in.mcp, transport="streamable-http") as running:
        async with running.http_client(headers=headers) as http:
            init = await http.post("/mcp", json=_initialize(version))
            session_headers = {
                "Mcp-Session-Id": init.headers["mcp-session-id"],
                "MCP-Protocol-Version": version,
            }
            await http.post("/mcp", headers=session_headers, json=INITIALIZED)
            tools = await http.post("/mcp", headers=session_headers, json=_rpc(2, "tools/list"))

    assert _result(init)["protocolVersion"] == version
    assert {t["name"] for t in _result(tools)["tools"]} == TOOLS


@pytest.mark.asyncio
async def test_sessionless_client_gets_2026_07_28_and_calls_a_tool(logged_in):
    async with asgi_server(logged_in.mcp, transport="streamable-http") as running:
        async with running.client(auth=GOOD_TOKEN, mode="auto") as client:
            version = client.protocol_version
            session_id = client.transport.get_session_id()
            result = await client.call_tool(
                "draft_new_issue", {"project_id": "demo", "subject": "Printer offline"}
            )

    assert version == SESSIONLESS_VERSION
    assert session_id is None
    assert "https://redmine.example.com/projects/demo/issues/new?" in result.content[0].text


# --- Login signing key ---

SIGNING_KEY = "test-signing-key-0123456789abcdefghij"  # 37 characters
SHORT_SIGNING_KEY = "test-signing-key-0123456789abcd"  # 31 characters


@pytest.fixture()
def store_parent(tmp_path, monkeypatch):
    """Point FastMCP at an empty home; return the folder that holds its store folders."""
    monkeypatch.setattr(fastmcp.settings, "home", tmp_path)
    return tmp_path / "oauth-proxy"


def _set_or_unset(monkeypatch, name: str, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, value)


def _start_server(
    monkeypatch, client_secret: str, signing_key: str | None, consent_screen: str | None = None
):
    """Import server.py afresh, as a start with these settings would; sys.modules is restored."""
    monkeypatch.setenv("REDMINE_URL", "https://redmine.example.com")
    monkeypatch.setenv("REDMINE_CLIENT_ID", "cid")
    monkeypatch.setenv("REDMINE_CLIENT_SECRET", client_secret)
    monkeypatch.setenv("MCP_BASE_URL", "http://127.0.0.1")
    monkeypatch.delenv("REDMINE_SCOPES", raising=False)
    _set_or_unset(monkeypatch, "MCP_JWT_SIGNING_KEY", signing_key)
    _set_or_unset(monkeypatch, "MCP_CONSENT_SCREEN", consent_screen)
    monkeypatch.delitem(sys.modules, "mcp_redmine_oauth.server", raising=False)
    with patch("dotenv.load_dotenv"):
        return importlib.import_module("mcp_redmine_oauth.server")


def _provider_kwargs(
    monkeypatch, signing_key: str | None, consent_screen: str | None = None
) -> dict:
    with patch("mcp_redmine_oauth.auth.RedmineProvider", wraps=RedmineProvider) as provider:
        _start_server(monkeypatch, "csec", signing_key, consent_screen)
    return provider.call_args.kwargs


def test_signing_key_is_passed_to_the_provider(store_parent, monkeypatch):
    assert _provider_kwargs(monkeypatch, SIGNING_KEY)["jwt_signing_key"] == SIGNING_KEY


@pytest.mark.parametrize("signing_key", [None, ""], ids=["unset", "empty"])
def test_unset_or_empty_signing_key_leaves_the_provider_default(
    store_parent, monkeypatch, signing_key
):
    assert _provider_kwargs(monkeypatch, signing_key)["jwt_signing_key"] is None


def test_short_signing_key_stops_the_server_without_showing_it(store_parent, monkeypatch):
    with pytest.raises(SystemExit) as stop:
        _start_server(monkeypatch, "csec", SHORT_SIGNING_KEY)

    message = str(stop.value)
    assert "MCP_JWT_SIGNING_KEY" in message and "32 characters" in message
    assert SHORT_SIGNING_KEY not in message


def test_with_signing_key_a_new_client_secret_keeps_the_store_folder(store_parent, monkeypatch):
    _start_server(monkeypatch, "old-secret", SIGNING_KEY)
    _start_server(monkeypatch, "new-secret", SIGNING_KEY)

    assert len(list(store_parent.iterdir())) == 1


def test_without_signing_key_a_new_client_secret_changes_the_store_folder(
    store_parent, monkeypatch
):
    """Today's behaviour when the setting is unset, as FastMCP 4.2.7 derives the folder."""
    _start_server(monkeypatch, "old-secret", None)
    _start_server(monkeypatch, "new-secret", None)

    assert len(list(store_parent.iterdir())) == 2


# --- Consent screen setting (DR-007) ---


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, True),
        ("", True),
        ("on", True),
        ("ON", True),
        (" remember ", "remember"),
        ("off", False),
    ],
    ids=["unset", "empty", "on", "ON", "remember-with-spaces", "off"],
)
def test_consent_screen_values(server, value, expected):
    assert server.parse_consent_screen(value) == expected


def test_unknown_consent_screen_value_stops_the_server(server):
    with pytest.raises(SystemExit) as stop:
        server.parse_consent_screen("yes")

    message = str(stop.value)
    assert "MCP_CONSENT_SCREEN" in message
    assert all(value in message for value in ("on", "remember", "off"))


def test_consent_screen_setting_is_passed_to_the_provider(store_parent, monkeypatch):
    kwargs = _provider_kwargs(monkeypatch, None, consent_screen="off")
    assert kwargs["require_authorization_consent"] is False


def test_consent_screen_remember_reaches_the_provider(store_parent, monkeypatch):
    started = _start_server(monkeypatch, "csec", None, consent_screen="remember")
    assert started.auth._require_authorization_consent == "remember"


def test_update_check_off_makes_no_pypi_call(monkeypatch):
    """The Docker image sets FASTMCP_CHECK_FOR_UPDATES=off: the start banner asks PyPI nothing."""
    monkeypatch.setenv("FASTMCP_CHECK_FOR_UPDATES", "off")
    monkeypatch.setattr(fastmcp, "settings", fastmcp.settings.__class__())

    with patch("fastmcp.utilities.version_check.get_latest_version") as fetch:
        assert check_for_newer_version() is None

    fetch.assert_not_called()
