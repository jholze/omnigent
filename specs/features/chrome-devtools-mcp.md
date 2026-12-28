# Chrome DevTools MCP as a default capability

Status: implemented on `feat/chrome-devtools-mcp`.

## Problem

Agents debugging web UI had no browser they could always rely on. The built-in
`browser_*` tools need the desktop app's embedded browser, and Playwright MCP
is configured by hand on two agents only.

## Decision

Inject one pinned `chrome-devtools` stdio MCP server into each session spec in
the runner, gated by a framework tool group, `chrome_devtools` (default on).
This reuses the existing tool-group opt-out and the runner's per-session spec
copy; no new transport or registry entry is needed. The MCP registry is for
credentialed remote services and was not used.

## Acceptance criteria

1. A session of any agent lists the `chrome-devtools` tools without agent YAML changes.
2. The server starts at the first MCP tool listing; Chrome starts at the first browser tool call.
3. Two sessions never share a server process, profile or cookies.
4. The package version is exact and passes `omnigent mcp-check`.
5. Usage statistics and CrUX lookups are disabled.
6. The five official skills are offered with the tool group and match the pinned release.
7. An agent, a project or a host can opt out; an agent's own `chrome-devtools` server wins.
8. Phone viewports work through `emulate` and `resize_page`.
9. Playwright agents and the embedded browser tools are unchanged.

## Out of scope

- The `chrome-devtools-cli`, `inspect-in-devtools` and `cookie-debugging` skills.
- Attaching to a user's running Chrome (`--browserUrl`, `--autoConnect`).
- A UI toggle; the opt-outs are file and environment based.

## Changelog

- Added `omnigent/chrome_devtools_mcp.py`, the `chrome_devtools` tool group and the runner hook.
- Vendored five official skills at `chrome-devtools-mcp@1.16.0` with `scripts/sync_chrome_devtools_skills.py`.
- Added `docs/chrome-devtools-mcp.md` and tests in `tests/test_chrome_devtools_mcp.py`.
- The server drops a `chrome_devtools` opt-out from bundles sent to runners and hosts that do not know the group (`NEGOTIATED_TOOL_GROUPS`).
