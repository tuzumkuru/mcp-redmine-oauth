"""FastMCP server entry point for the Redmine MCP server."""

from __future__ import annotations

import asyncio
import os
from importlib.metadata import version
from typing import Literal

from dotenv import load_dotenv
from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware

from mcp_redmine_oauth.auth import RedmineProvider
from mcp_redmine_oauth.client import RedmineClient
from mcp_redmine_oauth.drafts import register_draft_tools
from mcp_redmine_oauth.prompts import register_prompts
from mcp_redmine_oauth.resources import register_resources
from mcp_redmine_oauth.scopes import get_effective_scopes, set_allowed_scopes
from mcp_redmine_oauth.tools import register_tools

load_dotenv()

# Required configuration
REDMINE_URL = os.environ["REDMINE_URL"]
REDMINE_CLIENT_ID = os.environ["REDMINE_CLIENT_ID"]
REDMINE_CLIENT_SECRET = os.environ["REDMINE_CLIENT_SECRET"]

# Optional configuration
MCP_HOST = os.environ.get("MCP_HOST", "0.0.0.0")
MCP_PORT = int(os.environ.get("MCP_PORT", "8000"))
MCP_BASE_URL = os.environ.get("MCP_BASE_URL", f"http://localhost:{MCP_PORT}")
# Redmine URL as users reach it in a browser, for draft links (defaults to REDMINE_URL)
REDMINE_PUBLIC_URL = os.environ.get("REDMINE_PUBLIC_URL", REDMINE_URL)

# Key FastMCP signs its tokens with and derives the login store's key and folder from.
# When unset, FastMCP derives them from REDMINE_CLIENT_SECRET, so a new client secret
# logs every user out.
MIN_JWT_SIGNING_KEY_LENGTH = 32
MCP_JWT_SIGNING_KEY = os.environ.get("MCP_JWT_SIGNING_KEY") or None
if MCP_JWT_SIGNING_KEY and len(MCP_JWT_SIGNING_KEY) < MIN_JWT_SIGNING_KEY_LENGTH:
    # The message must never contain the key itself.
    raise SystemExit(
        f"MCP_JWT_SIGNING_KEY is shorter than {MIN_JWT_SIGNING_KEY_LENGTH} characters. "
        "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
    )


def parse_consent_screen(value: str | None) -> bool | Literal["remember"]:
    """Map MCP_CONSENT_SCREEN to FastMCP's require_authorization_consent (DR-007)."""
    setting = (value or "").strip().lower() or "on"
    if setting == "on":
        return True
    if setting == "remember":
        return "remember"
    if setting == "off":
        return False
    raise SystemExit(f"MCP_CONSENT_SCREEN must be on, remember or off, not {value!r}.")


# Consent page before the Redmine login: on (default), remember or off. See DR-007.
MCP_CONSENT_SCREEN = parse_consent_screen(os.environ.get("MCP_CONSENT_SCREEN"))

# FastMCP server (auth added after tool registration so scopes can be auto-collected)
mcp = FastMCP(
    name="Redmine FastMCP Server with OAuth",
    version=version("mcp-redmine-oauth"),
    instructions="MCP server for interacting with Redmine project management.",
)

# Redmine REST client
redmine = RedmineClient(base_url=REDMINE_URL)

# Register MCP surface — @requires_scopes decorators populate the scope registry as a side effect
register_tools(mcp, redmine)
register_draft_tools(mcp, REDMINE_PUBLIC_URL)
register_resources(mcp, redmine)
register_prompts(mcp, redmine)

# Optional: filter requested scopes to match what the Redmine OAuth app supports
REDMINE_SCOPES = os.environ.get("REDMINE_SCOPES")
if REDMINE_SCOPES:
    set_allowed_scopes(REDMINE_SCOPES.split())

# Auth provider — scopes auto-collected from @requires_scopes, filtered by REDMINE_SCOPES if set
auth = RedmineProvider(
    redmine_url=REDMINE_URL,
    client_id=REDMINE_CLIENT_ID,
    client_secret=REDMINE_CLIENT_SECRET,
    base_url=MCP_BASE_URL,
    scopes=get_effective_scopes(),
    jwt_signing_key=MCP_JWT_SIGNING_KEY,
    require_authorization_consent=MCP_CONSENT_SCREEN,
)
mcp.auth = auth


def main() -> None:
    asyncio.run(
        mcp.run_http_async(
            host=MCP_HOST,
            port=MCP_PORT,
            transport="streamable-http",
            middleware=[
                Middleware(
                    CORSMiddleware,
                    allow_origins=["*"],
                    allow_methods=["*"],
                    allow_headers=["*"],
                    expose_headers=["Mcp-Session-Id"],
                ),
            ],
        )
    )


if __name__ == "__main__":
    main()
