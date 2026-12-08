# Development Plan — Redmine FastMCP Server with OAuth

Progress: `[ ]` not started · `[-]` in progress · `[x]` done · `[!]` blocked · `[~]` skipped

Open work is in the backlog, by priority: Next, Soon and Someday. The maintainer picks a few items into a sprint (`S-NN`) when the work is needed. Finished work is in [CHANGELOG.md](../CHANGELOG.md), decisions in [decisions.md](decisions.md), risks in [risks.md](risks.md).

## Current sprint

**S-02:** stop logouts when a refresh answer is lost. Ends with a release.

- [x] **Login:** decide DR-006, how long a replaced refresh token keeps working
- [x] **Login:** implement DR-006 in `RedmineProvider`, with tests
- [x] **Docs:** update `docs/architecture.md`, DR-005 and `CHANGELOG.md`

## Backlog

### Next

- **Reading:** fix `get_issue_relations`, which gets 403 on every issue; read relations with `/issues/<id>.json?include=relations`, which the read scopes allow
- **Reading:** `list_issues` filters for author (also `"me"`), category and created or updated date; show author and created date in each row
- **Reading:** first line of the `list_issues` description says to use `assigned_to_id="me"` for the user's own issues
- **Reading:** `get_current_user` tool, for clients that show tools but not resources
- **Reading:** give the model the Redmine base URL once, so it can build issue links itself
- **MCP quality:** one pagination format for every list, ending with how many results are left and the offset for the next page
- **Reading:** custom field IDs in `get_issue_details`, and field names instead of IDs in history changes
- **Reading:** the project's issue custom fields in `get_project_details`; check first what a non-admin user gets
- **Reading:** `list_projects` tool with paging; `redmine://projects/active` reads every page, not the first 25
- **Reading:** `list_wiki_pages` tool
- **Reading:** search wiki pages
- **Drafts:** `status_id` in `draft_new_issue`
- **Drafts:** a long draft link can fail when the user is not logged in to Redmine, because the login redirect carries the whole link and a proxy may reject it; warn in the result when a link is longer than a set limit, and say to log in first

### Soon

- **Login:** keep the granted scopes in FastMCP's token and remove `_scope_store` (RISK-001)
- **Login:** hide tools the user's scopes do not allow (RISK-004)
- **Login:** read-only mode: no write scopes requested, write tools refused
- **Login:** decide the consent screen setting (RISK-003)
- **Login:** on `invalid_scope`, say which scopes to enable on the Redmine OAuth app
- **Login:** consent per MCP client
- **Login:** per-project agent permissions, narrower than the user's own
- **Reliability:** check settings at startup and stop with a clear message
- **Reliability:** `/health` route and Docker `HEALTHCHECK`
- **Reliability:** log requests, OAuth events and Redmine errors, without tokens or bodies
- **Reliability:** log the client's real IP behind a reverse proxy: trust `X-Forwarded-For` only from configured proxy addresses
- **Reliability:** tool errors set the MCP error flag; handle 401, 4xx, 5xx and network errors
- **Reliability:** escape IDs and page titles in URLs; reuse one HTTP client
- **MCP quality:** tool annotations on every tool, with a test
- **MCP quality:** tool allowlist by environment variable
- **MCP quality:** response size limit
- **MCP quality:** mark Redmine text as data, not instructions
- **MCP quality:** split `tools.py` by area
- **MCP quality:** fix `rename_wiki_page`
- **Repo:** dev dependencies, ruff and pyright, `.gitattributes`; `.dockerignore` keeps `README.md`
- **CI:** test Redmine in Docker, and lint, type check and integration tests against Redmine 6.1 and 7.0 (DR-004)
- **CI:** Dependabot

### Someday

- **Reading:** labels for list, user and version custom field values
- **Reading:** a project's trackers, statuses, categories, members and custom fields in one call
- **Reading:** list and download attachments
- **Reading:** Redmine plugins such as Agile and Checklists
- **Drafts:** `draft_wiki_page`
- **Writing:** time entries
- **Writing:** watchers and issue relations
- **Writing:** upload attachments
- **Security:** full review in `docs/reports/`: threat model, OAuth flow, token storage, scope enforcement, input handling, prompt injection, transport and CORS, logging, dependencies, static analysis, secrets in git history, container, reference deployment, GitHub repo settings
- **Release 1.0:** README, `.env.example`, deployment guide, LICENSE, SECURITY.md, image on GHCR
- **Release:** PyPI and the MCP registry
- **Redmine 7:** webhooks
