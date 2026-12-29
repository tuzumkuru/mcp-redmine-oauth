# Decisions

One row per decision, plus a section with **Context**, **Options**, **Decision** and **Consequences**. Status: `open`, `decided` or `superseded`.

| ID | Title | Status | Decision |
|----|-------|--------|----------|
| DR-001 | FastMCP version line | superseded | `fastmcp>=3.4.8,<4`; replaced by DR-005 |
| DR-002 | What to do with PR #2 | decided | Closed unmerged; the work is redone from scratch |
| DR-003 | How writes reach Redmine | decided | Link tools that open a prefilled Redmine form; write tools stay, shown only when the token holds the write scopes |
| DR-004 | How changes are tested | decided | Every change is tested in CI, including against a real Redmine (6.1 and 7.0), before release |
| DR-005 | Move to FastMCP 4.x | decided | `fastmcp>=4.2.7,<5`; replaces DR-001 |
| DR-006 | Refresh answers the client never stored | decided | A replaced refresh token works until the client uses the new one, at most 7 days; a late repeat gets a fresh token pair |
| DR-007 | Consent screen for MCP clients | decided | FastMCP's consent page at every sign-in by default; `MCP_CONSENT_SCREEN` = `on`, `remember` or `off` |

---

## DR-001 — FastMCP version line

**Context.** Claude Code could not log in: FastMCP before 3.2.0 rejected its loopback callback on a random port ([report](reports/2026-10-05-review.md) § *Claude Code login failure*). FastMCP 4.0 (2026-08-31) moves to the sessionless MCP protocol and has breaking changes. 3.x still gets security fixes; 3.4.8 shipped on 2026-10-04. 3.4.3 turned on a Host/Origin check by default that 3.4.4 reverted.

**Options**

| Option | For | Against |
|--------|-----|---------|
| `>=3.4.8,<4` | Fixes the login; all 90 tests pass on 3.4.8; no code change | Stays on the older protocol |
| Move to 4.x now | Newest protocol, scope step-up | Young (11 patch releases in 5 weeks); breaking changes |

**Decision.** `fastmcp>=3.4.8,<4`, released as v0.5.1 on 2026-10-06. Moving to 4.x is in the backlog. Superseded by DR-005 on 2026-12-05.

**Consequences.** The server speaks MCP up to protocol 2025-11-25. Per-tool scope challenges and sessionless MCP wait for the 4.x move.

## DR-002 — What to do with PR #2

**Context.** PR #2 (opened by an AI agent on 2026-03-09) attempted the hardening phase. The 2026-10-05 review found refresh tokens stored unencrypted in SQLite, a Redis option that crashes on start, a permission error in Docker, 7 failing existing tests, and an end-to-end test that is `assert True`. Its `/health` route and FastMCP's `disable_components` approach work.

**Options**

| Option | For | Against |
|--------|-----|---------|
| Fix and merge it | Some work reused | Most of it has to change; it also bumps the version on the branch |
| Close it and redo the hardening phase | Clean design on FastMCP's own storage | Writes the reusable parts again |

**Decision.** Closed unmerged on 2026-10-06, with a comment on the PR.

**Consequences.** Nothing from PR #2 is reused as code. The `/health` route and scope-based tool hiding are redone from scratch.

## DR-003 — How writes reach Redmine

**Context.** Agents should propose changes and a person should accept them, not agents writing on their own. Redmine 6.1's new-issue and edit-issue pages fill the form from `issue[...]` values in the link and save nothing until the user submits (`app/controllers/issues_controller.rb`, `new` and `edit`). The wiki edit page does not take text from the link. Redmine has no endpoint that tells a client which scopes its OAuth app holds, and asking for a scope the app lacks fails the login (`config/initializers/30-redmine.rb`).

**Options**

| Option | For | Against |
|--------|-----|---------|
| Write tools only | Simple | The agent writes without a person in the loop |
| Approval page on the server | Server-enforced approval | Pending-change store, page, expiry and audit log to build |
| Proposal notes or issues in Redmine | Approval inside Redmine | Needs webhooks (Redmine 7.0) or polling; Redmine cannot tell the user's click from the agent's |
| Link tools that open a prefilled Redmine form | No write by the agent; Redmine saves it as the user, with its own permissions and workflow | Not for wiki text or attachments; long text may hit the URL length limit |

**Decision.**
- Add link tools that return a prefilled Redmine form link. They need a login and no Redmine scope, since they call no Redmine API.
- Keep the write tools. Each needs its write scope and is shown only when the user's token holds it, so the scopes on the Redmine OAuth app decide whether direct writes are possible.
- No approval page.

**Consequences.**
- A deployment that grants only read scopes lets agents propose changes through links and nothing more.
- v0.6.0 adds the link tools. Tool visibility is to follow the granted scopes.
- Wiki changes go through the write tools where the scope allows it, or are shown as text to paste.

## DR-004 — How changes are tested

**Context.** The Claude Code login failure only showed against a real client and a real Redmine; unit tests with mocks passed. The server targets Redmine 6.1 and 7.0, and Redmine plugins and versions change the API's behaviour.

**Options**

| Option | For | Against |
|--------|-----|---------|
| Unit tests with mocks only | Fast | Misses OAuth, scope and API behaviour of a real Redmine |
| Manual testing against a live Redmine | Real behaviour | Not repeatable; risks real data |
| CI with unit tests plus integration tests against Redmine in Docker | Real behaviour on every change; version matrix; fake data only | Setup work; slower CI |

**Decision.** Every change is tested in CI before release: lint, type check and unit tests, plus integration tests against Redmine 6.1 and 7.0 running in Docker with seeded data and an OAuth app. Decided by the maintainer on 2026-10-06.

**Consequences.** CI runs the unit tests on every push and pull request from v0.6.0 (maintainer, 2026-10-13). A test Redmine (compose file and seed script) and the CI workflows that use it come next. New tools get an integration test.

## DR-005 — Move to FastMCP 4.x

**Context.** DR-001 kept the server on `fastmcp>=3.4.8,<4`. FastMCP 4.0 (2026-08-31) is built on MCP Python SDK v2. One server answers the handshake protocol versions 2024-11-05 to 2025-11-25 and the sessionless version 2026-07-28, chosen per connection. Advisory GHSA-78c8-3jhx-5mg7 (an authorization code or refresh token redeemed twice under concurrency) affects every release up to 4.2.3, 3.x included, and is fixed only in 4.2.4. Later releases change refresh tokens in `OAuthProxy`: a replaced refresh token presented again more than 60 seconds later ends the login (4.2.5), and revocation races are closed (4.2.7). 4.x also removes expired entries from its login store and can expire unused client registrations. On 4.2.7 all 116 unit tests pass with no code change, on Python 3.11 and 3.13. The server answers protocol versions 2025-03-26, 2025-06-18, 2025-11-25 and 2026-07-28. A login store written by 3.4.11 is read by 4.2.7.

**Options**

| Option | For | Against |
|--------|-----|---------|
| Stay on `>=3.4.8,<4` | No change | The advisory stays open; no handling of refresh token reuse; the login store is never cleaned; no sessionless protocol |
| `>=4.2.7,<5` | Advisory fixed; refresh and revocation fixes; old and new clients served; no code change | Young line with frequent OAuth changes; FastMCP's calls to Redmine use httpx2 and the system CA store |
| `>=4.2.7,<4.3` | As above, with fewer unreviewed changes | Each minor release, security fixes included, needs a manual bump |

**Decision.** `fastmcp>=4.2.7,<5`. Decided by the maintainer on 2026-12-05.

**Consequences.**
- The move needs no source change. `pyproject.toml`, `AGENTS.md`, `docs/architecture.md`, `README.md` and `CHANGELOG.md` change, and tests for the server start, the protocol versions and the refresh path are added.
- New clients use the sessionless protocol, so no feature may depend on MCP session state (RISK-004).
- A replaced refresh token presented after 60 seconds logs the user out. The S-01 fix that accepts it again within 60 seconds builds on 4.x. DR-006 replaces this fix: the replaced token now works until the client uses the new one, for at most 7 days.
- `_extract_upstream_claims` also runs on the silent refresh, so RISK-001 narrows to restarts.
- A login store on a volume survives later FastMCP upgrades, since its format and keys did not change.
- DR-001 is superseded.

## DR-006 — Refresh answers the client never stored

**Context.** A client sends a refresh. The server replaces the refresh token and answers, but the client never stores the answer, for example because the machine enters standby during the request. Later the client sends the old refresh token again. Since v0.8.0, `RedmineProvider` gives the same answer again for 60 seconds. After that, FastMCP's `load_refresh_token` calls `_end_grant_on_refresh_reuse`, which ends the grant, and the user must log in again. A machine in standby may wake for a few seconds once an hour, so the repeat can come an hour later. Claude Code issue [#113094](https://github.com/anthropics/claude-code/issues/113094) describes the same sequence on macOS.

[RFC 9700 § 4.14.2](https://www.rfc-editor.org/rfc/rfc9700.html#section-4.14.2) requires public clients' refresh tokens to be rotated or sender-constrained. With rotation, a party that presents an invalidated refresh token "will inform the authorization server of the breach", and the server "will revoke the active refresh token". The [MCP specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization/security-considerations) requires rotation for public clients and says access tokens SHOULD be short-lived. Neither says when the previous token must stop working. Practice differs:

- Cloudflare's `workers-oauth-provider`, used by Cloudflare's and Sentry's remote MCP servers: "The immediately previous token remains valid until its replacement is first used, allowing a client to retry after losing a refresh response" ([docs](https://github.com/cloudflare/workers-oauth-provider/blob/main/docs/authorization-server.md)). A repeat with the previous token gets a fresh pair ([source](https://github.com/cloudflare/workers-oauth-provider/blob/main/src/oauth-provider.ts)).
- Doorkeeper, the OAuth provider in Redmine, can keep the old token until "one of the new tokens is first used", and also issues a fresh pair on a repeat ([source](https://github.com/doorkeeper-gem/doorkeeper/blob/main/lib/doorkeeper/oauth/refresh_token_request.rb)).
- Shopify: "an app can retry its previously stored refresh token until it starts using the replacement refresh token", for at most 30 days ([changelog](https://shopify.dev/changelog/more-resilient-refreshes-for-expiring-offline-access-tokens)).
- Okta allows a grace period of 0 through 60 seconds ([guide](https://developer.okta.com/docs/guides/refresh-tokens/main/)).

FastMCP 4.2.7 has no setting for this. FastMCP issue [#4901](https://github.com/PrefectHQ/fastmcp/issues/4901), which asks for a grace period, is open.

**Options**

| Option | For | Against |
|--------|-----|---------|
| Keep the 60-second window | No change | A repeat after 60 seconds still logs the user out |
| A longer fixed window (hours or a day) | One constant changes | No fixed window covers every sleep; the old token keeps working after the client has used the new one |
| Old token works until the new refresh token is used, at most 7 days; a late repeat gets a fresh pair | Covers a repeat of any delay up to the cap; the access token is always fresh; a skipped token presented later still ends the grant | Redmine is called on each late repeat; a client session that did store the skipped token is logged out when it uses it |
| As above, but a late repeat gets the stored answer again | No Redmine call; a session that did store the answer is not harmed | The stored access token may have expired; two parties with the same refresh token each get a copy and stay in step, so reuse is caught only when one falls two refreshes behind |
| Longer FastMCP access tokens (`fastmcp_access_token_expiry_seconds`) | Fewer client refreshes, so fewer lost answers; one setting | Does not remove the fault; departs from the MCP SHOULD on short-lived access tokens |

**Decision.** Decided by the maintainer on 2026-12-07:

- A replaced refresh token keeps working until the client first presents the newest refresh token issued for it, and at most 7 days after the refresh. After that, it goes to FastMCP, which ends the grant (RFC 9700 § 4.14.2).
- A repeat within 60 seconds of the refresh gets the stored answer, as today. This covers concurrent refreshes, where a fresh pair would skip the token the other request has just received.
- A later repeat gets a fresh pair. FastMCP cannot refresh with the old token itself: on rotation, `exchange_refresh_token` deletes the old token's JTI mapping and refresh token record, and checks both on the next refresh. Issuing tokens directly would need FastMCP's private stores. Instead, the newest refresh token from the stored answer is passed to `super().load_refresh_token` and `super().exchange_refresh_token`. Both are public, and FastMCP then records that token as rotated. FastMCP ends the grant on a later use of it only after its own 60-second grace, so `RedmineProvider` keeps the hash of that skipped token for 7 days and ends the grant with the public `revoke_token` on its first use. This needs no private API.
- The state stays in process memory. Keeping it in FastMCP's encrypted store needs either the private `_client_storage` or a copy of FastMCP's store setup passed in as `client_storage`, and FastMCP never cleans up a store passed in. It would also put live tokens on disk, where FastMCP keeps only hashes of its own refresh tokens. A restart matters only when it falls between a lost answer and the repeat.
- Longer access tokens are not part of this decision.

**Consequences.**

- `RecentRefreshes` keeps one entry per refresh until its newest refresh token is used or 7 days pass. An entry holds two signed tokens and a few fields, a few kilobytes, so memory stays small.
- A restart loses the entries. A client whose answer was lost before a restart is logged out at its repeat, as today.
- The server must run as one replica. A second replica would not see the entries, and its FastMCP would end the grant.
- Only `load_refresh_token` and `exchange_refresh_token` are overridden, as now. `load_refresh_token` also closes an entry when its newest refresh token arrives. `load_access_token` is not overridden, because only the new refresh token ends the window. `REFRESH_RETRY_WINDOW_SECONDS` and its comment change.
- Tests: a repeat after an hour gets a fresh pair with one Redmine call; a repeat within 60 seconds gets the stored answer; the old token after the new one was used ends the grant; a skipped token presented later ends the grant; two lost answers in a row; a repeat after 7 days; concurrent repeats; a repeat racing the new refresh token; another client's token; pruning. A manual test with Claude Code and a machine in standby.
- Security cost: while the real client has not yet used its new refresh token, a thief with the old token gets a pair. The real client's token is then skipped, and its next use ends the grant, so the theft is caught one step later. The cap limits how long the old token works.
- A client session that stored the answer while another session sent the old token late is logged out when it uses the skipped token. Cloudflare's library rejects such a token too.
- DR-005's consequence about the 60-second fix and the refresh paragraph in `docs/architecture.md` change with the code.
- Claude Code has open issues of its own in which sessions send a spent refresh token, such as [#114250](https://github.com/anthropics/claude-code/issues/114250), seen against Cloudflare's library. This removes the server's part, so not every logout goes away.

## DR-007 — Consent screen for MCP clients

**Context.** `RedmineProvider` passes `require_authorization_consent=False` to `OAuthProxy`, so FastMCP's consent screen is off. It has been off since the first version (RISK-003). It was turned off to avoid two consent pages in a row, FastMCP's and Redmine's (the maintainer, 2026-12-28). Client registration at `/register` is open, and all clients reach Redmine through the server's one Redmine OAuth app. Redmine's own authorization page therefore names the server, never the MCP client. An attacker can register a client with their own redirect URI and send a user a sign-in link. If Redmine does not show its page again, which Doorkeeper may skip for an app the user has already approved (not checked), the user's authorization code goes to the attacker, who redeems it with their own PKCE verifier.

The [MCP specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization/security-considerations#confused-deputy-problem) says: "MCP proxy servers using static client IDs **MUST** obtain user consent for each dynamically registered client before forwarding to third-party authorization servers (which may require additional consent)." FastMCP's default is `True`, and its docstring says that turning it off removes "FastMCP's consent and browser binding checks" and that "ordinary upstream consent is not equivalent".

FastMCP 4.2.7 offers:

- `True`: a page from the server that names the client and its redirect URI, with Allow and Deny, on every sign-in. The sign-in is bound to the browser that approved it by a signed cookie.
- `"remember"`: the same page the first time, then silent approval for the same client and redirect URI in the same browser. Cross-site navigations are still prompted.
- `allowed_client_redirect_uris`: a list of redirect URI patterns that registered clients may use. It blocks unknown redirect URIs, but every deployment has to list its own clients.

The page shows the server's name, icon and website from the `FastMCP` object. Its layout, text and language are fixed by FastMCP.

**Options**

| Option | For | Against |
|--------|-----|---------|
| Keep `False` | No change | Breaks the MCP MUST; the confused-deputy attack stays open |
| `True` | FastMCP's default; strongest protection; sign-ins are rare because refresh tokens keep logins | One more page at each sign-in |
| `"remember"` | One more page only the first time per client and browser | Weaker than `True`, by FastMCP's own description |
| `allowed_client_redirect_uris` only | No extra page | Each deployment must list its clients' redirect URIs; a new client fails until it is added; does not meet the MCP MUST |

**Decision.** `require_authorization_consent=True`. Decided by the maintainer on 2026-12-28. `"remember"` was considered first and dropped: FastMCP shows the page anyway for every sign-in that arrives from another site, such as claude.ai, Gemini Enterprise or a link in an email, so it would save the page only for clients that open the browser themselves, such as Claude Code.

The setting is the operator's choice, because the server is public and used elsewhere. `MCP_CONSENT_SCREEN` takes `on` (the default, `True`), `remember` (`"remember"`) or `off` (`False`); any other value stops the server at startup. `off` breaks the MCP MUST quoted above, and FastMCP logs a warning at startup. Added by the maintainer on 2026-12-28.

**Consequences.**

- The page appears at every sign-in, for every client. It does not appear on token refreshes or tool calls. A login lasts as long as the client keeps refreshing: FastMCP gives its refresh token the upstream lifetime, or one year when Redmine sends none. So a user sees the page when a client connects for the first time, and again only after the login is lost.
- Logged-in users are not affected. They see the page at their next sign-in.
- The page shows the server's name from the `FastMCP` object.
- With `remember`, FastMCP keeps approvals in a browser cookie keyed on the client ID, redirect URI and scopes, and still shows the page for every sign-in that arrives from another site.
- `RedmineProvider`'s default changes, `server.py` reads `MCP_CONSENT_SCREEN`, tests cover the page, a sign-in without approval and each value of the setting, and the login flow in `docs/architecture.md` gets the consent step. RISK-003 is closed.
