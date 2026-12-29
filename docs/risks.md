# Risks

One row per risk, plus a section where a risk needs detail. Scoring: likelihood and impact `H`/`M`/`L`; score `critical`, `high`, `medium` or `low` (H×H critical, H×M or M×H high, M×M, H×L or L×H medium, otherwise low). Status: `open`, `mitigated`, `monitoring` or `resolved`.

| ID | Title | Likelihood | Impact | Score | Mitigation | Status |
|----|-------|------------|--------|-------|------------|--------|
| RISK-001 | Server treats a user as having every scope after a restart | H | M | high | Keep scopes in the FastMCP token | open |
| RISK-002 | Recreating the container logs every user out | H | M | high | Login store on a volume; set `MCP_JWT_SIGNING_KEY` so the store does not depend on `REDMINE_CLIENT_SECRET`; keep that key and `MCP_BASE_URL` unchanged | open |
| RISK-003 | Consent screen is off, so the confused-deputy protection is off | M | H | high | FastMCP's consent page at every sign-in (DR-007) | resolved |
| RISK-004 | Per-session tool hiding will not work on the sessionless MCP protocol | M | M | medium | Use per-tool scope checks, not session state | open |
| RISK-005 | Clients whose metadata lists a fixed loopback port (e.g. GitHub Copilot CLI) cannot log in | M | L | low | Watch; `enable_cimd=False` if needed | monitoring |

## RISK-001 — Scope over-grant after restart

`RedmineProvider._extract_upstream_claims` stores the granted scopes in an in-memory dict keyed by the Redmine access token. A token with no entry makes `RedmineTokenVerifier` fall back to all registered scopes. Redmine still enforces the user's real permissions, so the effect is that the server's own scope check stops working. On FastMCP 3.x the silent refresh skipped that method; FastMCP 4 calls it on every refresh. The dict is still lost on restart and never pruned, so once logins survive a restart (RISK-002), a token issued before the restart has no entry.

## RISK-002 — Logins lost on container recreate

The server passes no `client_storage` to `OAuthProxy`, so FastMCP keeps every client registration and token in an encrypted file store under `$FASTMCP_HOME/oauth-proxy/<key fingerprint>/`. Without a volume on that folder, a recreated container forgets every client and token. The JWT signing key, the store's encryption key and the folder name are all derived from one value: `MCP_JWT_SIGNING_KEY` when it is set, otherwise `REDMINE_CLIENT_SECRET`.

Mitigation: the image sets `FASTMCP_HOME=/data/fastmcp` and the compose file mounts a named volume there, so logins survive a restart or recreate. With `MCP_JWT_SIGNING_KEY` set, a new `REDMINE_CLIENT_SECRET` keeps the keys and the folder; without it, a new client secret still logs everyone out. Setting the key for the first time, or changing it, logs everyone out once. Changing `MCP_BASE_URL` or the `/mcp` path does too, because issued tokens carry the old issuer and audience. Whether the Redmine refresh tokens in the store still work after the Redmine client secret is replaced is not tested.
