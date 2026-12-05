# Risks

One row per risk, plus a section where a risk needs detail. Scoring: likelihood and impact `H`/`M`/`L`; score `critical`, `high`, `medium` or `low` (H×H critical, H×M or M×H high, M×M, H×L or L×H medium, otherwise low). Status: `open`, `mitigated`, `monitoring` or `resolved`.

| ID | Title | Likelihood | Impact | Score | Mitigation | Status |
|----|-------|------------|--------|-------|------------|--------|
| RISK-001 | Server treats a user as having every scope after a restart | H | M | high | Keep scopes in the FastMCP token | open |
| RISK-002 | Recreating the container logs every user out | H | M | high | Fixed signing key, storage on a volume | open |
| RISK-003 | Consent screen is off, so the confused-deputy protection is off | M | H | high | Decide the consent setting | open |
| RISK-004 | Per-session tool hiding will not work on the sessionless MCP protocol | M | M | medium | Use per-tool scope checks, not session state | open |
| RISK-005 | Clients whose metadata lists a fixed loopback port (e.g. GitHub Copilot CLI) cannot log in | M | L | low | Watch; `enable_cimd=False` if needed | monitoring |

## RISK-001 — Scope over-grant after restart

`RedmineProvider._extract_upstream_claims` stores the granted scopes in an in-memory dict keyed by the Redmine access token. A token with no entry makes `RedmineTokenVerifier` fall back to all registered scopes. Redmine still enforces the user's real permissions, so the effect is that the server's own scope check stops working. On FastMCP 3.x the silent refresh skipped that method; FastMCP 4 calls it on every refresh. The dict is still lost on restart and never pruned, so once logins survive a restart (RISK-002), a token issued before the restart has no entry.

## RISK-002 — Logins lost on container recreate

With no `client_storage`, FastMCP keeps encrypted login state under `~/.fastmcp` inside the container. The compose file has no volume and there is no fixed `JWT_SIGNING_KEY`, so a recreated container forgets every client and token.
