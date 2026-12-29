# Architecture — Redmine FastMCP Server with OAuth

## Components

```
MCP Client (e.g. Claude Desktop)
        │
        │  MCP over Streamable HTTP
        │  Authorization: Bearer <fastmcp-jwt>
        ▼
┌──────────────────────────┐
│      FastMCP 4 Server    │
│                          │
│  OAuthProxy              │──── back-channel token exchange ────▶ Redmine OAuth
│  Token Store (encrypted) │◀─── access token + refresh token ────
│                          │
│  Tools                   │──── REST API calls ─────────────────▶ Redmine API
│                          │     Authorization: Bearer <redmine-token>
└──────────────────────────┘
```

The server answers MCP on `/mcp` and chooses the protocol version per connection. It serves the handshake versions 2024-11-05 to 2025-11-25, where the client opens a session with `initialize`, and the sessionless version 2026-07-28.

---

## Authentication Flow

FastMCP 4's `OAuthProxy` is used. It bridges Redmine's OAuth 2.0 endpoints to the MCP client, handling the confidential client exchange server-side.

1. MCP client connects to FastMCP and discovers OAuth metadata via `/.well-known/oauth-authorization-server`.
2. Client sends the user to FastMCP's `/authorize`.
3. FastMCP shows its own consent page, which names the client and its redirect URI, with Allow and Deny. It does so at every sign-in, and binds the sign-in to the browser that pressed Allow with a signed cookie (DR-007). Deny sends `access_denied` back to the client.
4. After Allow, FastMCP redirects the user to Redmine's authorization endpoint (with auto-collected scopes, filtered by `REDMINE_SCOPES` if set). Redmine may then show its own authorization page, which names the server, not the client.
5. After user consent, Redmine sends the authorization code to FastMCP's `/auth/callback`. FastMCP refuses it without the consent cookie.
6. FastMCP performs the back-channel code exchange using `REDMINE_CLIENT_ID` + `REDMINE_CLIENT_SECRET`.
7. FastMCP stores the Redmine access token + refresh token encrypted in the token store.
8. FastMCP issues its own short-lived JWT to the MCP client.
9. **The MCP client only ever sees the FastMCP JWT — the Redmine token never leaves the server.**

For subsequent requests:
- Client sends `Authorization: Bearer <fastmcp-jwt>` with every MCP request.
- FastMCP validates the JWT, looks up the corresponding Redmine token, and injects it into Redmine API calls.
- Token refresh is handled transparently by FastMCP before each Redmine call.
- When the client refreshes its own tokens, FastMCP replaces the refresh token every time. `RedmineProvider` keeps each refresh in memory, so a client that lost the answer, for example because the machine went into standby, is not logged out (DR-006). If the same client presents the old refresh token again within 60 seconds, it gets the same answer, so concurrent refreshes stay in step. A later repeat gets new tokens, made through FastMCP with the newest refresh token issued for the old one. The old refresh token works until the client presents that newest refresh token, and at most 7 days after the refresh. After that, FastMCP takes it as a replay and ends the login. A refresh token that a late repeat skipped also ends the login when it is used. The entries are lost on restart, and the server must run as one replica.

**Multi-user:** Each MCP client session has its own FastMCP JWT and its own stored Redmine token. The server is multi-tenant by design.

---

## Request Flow (Tool Call)

```
Client                  FastMCP                 Redmine
  │                        │                       │
  │── MCP tool call ───────▶│                       │
  │   Bearer: <jwt>         │                       │
  │                         │ validate JWT          │
  │                         │ look up Redmine token │
  │                         │─── GET /issues ──────▶│
  │                         │    Bearer: <redmine>  │
  │                         │◀── 200 JSON ──────────│
  │◀── MCP result ──────────│                       │
```

---

## Module Design

All modules live under the `mcp_redmine_oauth` package (`src/mcp_redmine_oauth/`).

| Module | Responsibility |
|---|---|
| `server.py` | FastMCP app entry point; registers tools/resources, collects scopes, creates auth, starts server |
| `auth.py` | `RedmineProvider` (OAuthProxy subclass) + `RedmineTokenVerifier`; scope capture from token exchange |
| `scopes.py` | `@requires_scopes` decorator, scope registry, allowlist filter, `check_scope` helper |
| `client.py` | Thin async HTTP client wrapping Redmine REST API; receives Bearer token per call |
| `tools.py` | MCP tools: `get_issue_details`, `search_issues`, `list_issues`, `get_issue_relations`, `get_project_details`, `get_project_versions`, `list_time_entries`, `create_issue`, `update_issue`, `create_project`, `update_project`, `get_wiki_page`, `update_wiki_page`, `rename_wiki_page` |
| `drafts.py` | Draft tools: `draft_new_issue`, `draft_issue_update`, `draft_new_project`. Build links to Redmine forms filled in with proposed values; they call no Redmine API (DR-003) |
| `resources.py` | MCP resources: `projects/active`, `trackers`, `users/me`, `issue-statuses`, `enumerations/priorities` |
| `prompts.py` | MCP prompts: `summarize_ticket`, `draft_bug_report` |

The package exposes a console entry point `mcp-redmine-oauth` (defined in `pyproject.toml`) that calls `server:main`.

Tools and resources retrieve the current session's Redmine token via FastMCP's `get_access_token()` dependency and pass it to `client.py`.

---

## Token Storage

The server uses FastMCP's default store: `OAuthProxy` keeps client registrations, Redmine tokens and its own token records in encrypted files under `$FASTMCP_HOME/oauth-proxy/<key fingerprint>/`. The JWT signing key, the encryption key and the folder name are derived from `MCP_JWT_SIGNING_KEY` when it is set, and from `REDMINE_CLIENT_SECRET` when it is not. `server.py` passes the setting to `RedmineProvider` as `jwt_signing_key` and refuses to start with one shorter than 32 characters.

The Docker image sets `FASTMCP_HOME=/data/fastmcp`, and `docker-compose.yml` mounts a named volume there, so logins survive a container recreate as long as the key material (`MCP_JWT_SIGNING_KEY`, or `REDMINE_CLIENT_SECRET` without it) and `MCP_BASE_URL` stay the same (RISK-002). Outside Docker, `FASTMCP_HOME` defaults to the user data folder, `~/.local/share/fastmcp` on Linux.

The granted scopes are kept in memory and are lost on restart (RISK-001).

---

## Scope Architecture

Scopes are declared directly on each tool/resource using the `@requires_scopes` decorator:

```python
@mcp.tool()
@requires_scopes(VIEW_ISSUES, SEARCH_PROJECT)
async def search_issues(query: str) -> str: ...
```

**Scope lifecycle:**

1. **Declaration** — `@requires_scopes(...)` on each tool/resource registers scopes to a global `_registry` at decoration time.
2. **Collection** — `server.py` calls `register_tools()` / `register_resources()` first (populating `_registry`), then collects scopes via `get_effective_scopes()`.
3. **Filtering** — If `REDMINE_SCOPES` env var is set, only the intersection of declared and allowed scopes is requested. This prevents OAuth errors when the Redmine app doesn't support all declared scopes.
4. **Authorization** — Collected scopes are passed to `RedmineProvider` and sent to Redmine in the OAuth authorization URL.
5. **Capture** — `_extract_upstream_claims` captures granted scopes from Redmine's token exchange response into `scope_store`.
6. **Enforcement** — At call time, the `@requires_scopes` wrapper checks the token's granted scopes and returns a descriptive error if any are missing.

**Current scope mapping:**

| Tool / Resource | Required Scopes |
|---|---|
| `get_issue_details` | `view_issues` |
| `search_issues` | `view_issues`, `search_project` |
| `list_issues` | `view_issues` |
| `get_issue_relations` | `view_issues` |
| `get_project_details` | `view_project` |
| `get_project_versions` | `view_project` |
| `list_time_entries` | `view_time_entries` |
| `create_issue` | `add_issues` |
| `update_issue` | `edit_issues` |
| `create_project` | `add_project` |
| `update_project` | `edit_project` |
| `get_wiki_page` | `view_wiki_pages` |
| `update_wiki_page` | `edit_wiki_pages` |
| `rename_wiki_page` | `rename_wiki_pages` |
| `summarize_ticket` | `view_issues` |
| `draft_bug_report` | `view_project` |
| `active_projects` | `view_project` |
| `trackers` | `view_project` |
| `issue-statuses` | `view_issues` |
| `enumerations/priorities` | `view_issues` |
| `current_user` | _(auth only)_ |

---

## Configuration

| Variable | Required | Default | Description |
|---|---|---|---|
| `REDMINE_URL` | Yes | — | Base URL of the Redmine instance |
| `REDMINE_CLIENT_ID` | Yes | — | OAuth application Client ID from Redmine |
| `REDMINE_CLIENT_SECRET` | Yes | — | OAuth application Client Secret from Redmine |
| `REDMINE_SCOPES` | No | _(all declared)_ | Allowlist filter: space-separated scopes your Redmine app supports. Only the intersection of this and tool-declared scopes is requested. Omit to request all. |
| `MCP_HOST` | No | `0.0.0.0` | FastMCP bind host |
| `MCP_PORT` | No | `8000` | FastMCP bind port |
| `MCP_BASE_URL` | No | `http://localhost:MCP_PORT` | Public-facing URL for OAuth redirects |
| `MCP_JWT_SIGNING_KEY` | No | _(derived from `REDMINE_CLIENT_SECRET`)_ | Key material for the JWT signing key and the login store's key and folder; at least 32 characters (see Token Storage) |
| `MCP_CONSENT_SCREEN` | No | `on` | Passed to `RedmineProvider` as `require_authorization_consent`: `on` (`True`), `remember` (`"remember"`) or `off` (`False`); any other value stops the server. `off` breaks the MCP spec's consent requirement (DR-007) |

The Docker image also sets `FASTMCP_CHECK_FOR_UPDATES=off`, so FastMCP's start banner makes no call to PyPI to look for a newer release.

---

## Redmine OAuth App Registration

In Redmine: **Administration → Applications → New Application**

- **Redirect URI:** `http://<MCP_HOST>:<MCP_PORT>/auth/callback`
- **Confidential client:** yes (requires Client Secret)
- **Scopes:** select the scopes your tools need (e.g. View Issues, View Projects, Search Project)
