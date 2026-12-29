# Changelog

All notable changes to this project are documented here.

Format: [Keep a Changelog](https://keepachangelog.com/).
Versioning: [Semantic Versioning](https://semver.org/).

Add entries under `[Unreleased]` as work lands. At version-bump time, rename
`[Unreleased]` to `[X.Y.Z] — YYYY-MM-DD` and open a new empty `[Unreleased]`
above it. The CHANGELOG update belongs in the **same commit** as the version bump.

---

## [Unreleased]

## [0.8.2] — 2026-12-29

### Added

- `MCP_CONSENT_SCREEN` setting: `on` (default), `remember` or `off` (DR-007).

### Changed

- The server shows FastMCP's consent page at every sign-in, naming the client that asks (DR-007). Before, it was off, so a client registered by anyone could get a user's sign-in without the user seeing which client asked.

## [0.8.1] — 2026-12-07

### Fixed

- A client that lost the answer to a token refresh and sent the old refresh token again more than 60 seconds later was logged out, for example after the machine woke from standby (DR-006). The old refresh token now keeps working until the client presents the newest refresh token issued for it, and at most 7 days after the refresh. A repeat within 60 seconds still gets the same answer; a later repeat gets new tokens. After that, the old refresh token ends the login, as before.

## [0.8.0] — 2026-12-05

### Added

- `MCP_JWT_SIGNING_KEY` setting, optional (RISK-002). When set, the login tokens and FastMCP's encrypted login store take their keys from it instead of `REDMINE_CLIENT_SECRET`, so a new Redmine client secret no longer starts an empty store. It must be at least 32 characters, or the server does not start. Setting it on an existing deployment logs everyone out once; it must never change afterwards. When it is not set, nothing changes.

### Changed

- Require `fastmcp>=4.2.7` (DR-005). The server also answers the sessionless MCP protocol version 2026-07-28, and still answers the handshake versions up to 2025-11-25, so clients on earlier versions keep working.
- A refresh token presented again more than 60 seconds after it was replaced ends that login.
- A silent token refresh records the scopes Redmine returns for the new token, as a client refresh already did.
- The Docker image turns off FastMCP's update check (`FASTMCP_CHECK_FOR_UPDATES=off`), so the server no longer calls PyPI when it starts.

### Fixed

- An authorization code or refresh token could be redeemed twice by concurrent requests (FastMCP advisory GHSA-78c8-3jhx-5mg7).
- A client that lost the answer to a token refresh was logged out. For 60 seconds after a refresh, the same client gets the same new tokens again for the old refresh token, and concurrent refreshes with one token all get the answer of the first.
- The debug log no longer shows the last characters of a Redmine access token.
- Recreating the Docker container logged every user out (RISK-002). The image now keeps FastMCP's encrypted login store in `/data/fastmcp` (`FASTMCP_HOME`), and `docker-compose.yml` mounts the `fastmcp-data` volume there. A deployment with its own compose file needs a volume on `/data/fastmcp`.

## [0.7.0] — 2026-11-14

### Changed

- `get_issue_details` pages the issue history: `journal_offset` and `journal_limit` (1 to 100, or 0 for all). By default it shows the newest 25 entries instead of the oldest 25, numbers each entry, and says which offset reads the earlier ones.

## [0.6.0] — 2026-10-18

### Added

- Draft tools `draft_new_issue`, `draft_issue_update` and `draft_new_project`: each returns a link to the Redmine form filled in with the proposed values. Nothing is saved until the user submits the form, and Redmine saves it as that user. Text that would make the link too long is returned separately for the user to paste.
- `REDMINE_PUBLIC_URL`: the Redmine URL used in draft links, when it differs from `REDMINE_URL`.
- CI: unit tests on Python 3.11 to 3.13 for every push and pull request.

## [0.5.1] — 2026-10-06

### Changed

- Require `fastmcp>=3.4.8`.

### Fixed

- Claude Code could not log in: FastMCP before 3.2.0 rejected its OAuth callback
  (`http://localhost:<port>/callback`) because the port did not match the client's
  metadata document. FastMCP 3.2.0+ accepts any port on loopback (RFC 8252 § 7.3).
