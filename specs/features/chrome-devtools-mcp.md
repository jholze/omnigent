# Chrome DevTools MCP as a default capability

Status: implemented on `feat/chrome-devtools-mcp`.

## Problem

Agents debugging web UI had no browser they could always rely on. The built-in
`browser_*` tools need the desktop app's embedded browser, and Playwright MCP
is configured by hand on two agents only.

## Decision

Inject one pinned `chrome-devtools` stdio MCP server into the spec of each session
whose agent has unsandboxed OS access, gated by a framework tool group,
`chrome_devtools` (default on).
This reuses the existing tool-group opt-out and the runner's per-session spec
copy; no new transport or registry entry is needed. The MCP registry is for
credentialed remote services and was not used.

## Acceptance criteria

The IDs match issue #312.

- AC-1 A session of any agent or declared sub-agent whose `os_env` is unsandboxed gets the `chrome-devtools` server without agent YAML changes. [CHANGED v0.25.0-fork 2026-12-28: AC-10 excludes confined agents; sub-agents named]
  ~~A session of any agent lists the `chrome-devtools` tools without agent YAML changes.~~
- AC-2 The server starts at the first MCP tool listing; Chrome starts at the first browser tool call.
- AC-3 Two sessions never share a server process, profile or cookies.
- AC-4 The package version is exact and passes `omnigent mcp-check`.
- AC-5 Usage statistics and CrUX lookups are disabled.
- AC-6 The five official skills are offered to the agents that can have the server and match the pinned release.
- AC-7 An agent, a project or a host can opt out; an agent's own `chrome-devtools` server wins. The session's own workspace names the project.
- AC-8 Phone viewports work through `emulate` and `resize_page`.
- AC-9 A runner or host that does not know the `chrome_devtools` group receives the bundle without that key. [NEW v0.25.0-fork 2026-12-28: main now negotiates tool groups]
- AC-10 An agent whose `os_env` is missing or limits files or network gets neither the default server nor its skills, also when a policy forces the sandbox at agent start. [NEW v0.25.0-fork 2026-12-28: MCP servers run outside the sandbox]
- AC-11 The default server refuses `file:` navigation. [NEW v0.25.0-fork 2026-12-28: review finding]
- AC-12 A session's server lives until that session ends and does not count against the shared MCP pool limit. [NEW v0.25.0-fork 2026-12-28: review finding]
- AC-13 Playwright agents and the embedded browser tools are unchanged. [NEW v0.25.0-fork 2026-12-28: was criterion 9 here, which collided with AC-9 of the issue]

## Out of scope

- The `chrome-devtools-cli`, `inspect-in-devtools` and `cookie-debugging` skills.
- Attaching to a user's running Chrome (`--browserUrl`, `--autoConnect`).
- A UI toggle; the opt-outs are file and environment based.

## Changelog

- Added `omnigent/chrome_devtools_mcp.py`, the `chrome_devtools` tool group and the runner hook.
- Vendored five official skills at `chrome-devtools-mcp@1.16.0` with `scripts/sync_chrome_devtools_skills.py`.
- Added `docs/chrome-devtools-mcp.md` and tests in `tests/test_chrome_devtools_mcp.py`.
- The server drops a `chrome_devtools` opt-out from bundles sent to runners and hosts that do not know the group (`NEGOTIATED_TOOL_GROUPS`).
- The default is limited to agents with unsandboxed OS access, applies to declared sub-agents, and refuses `file:` navigation.
- Session-owned MCP servers left the runner's shared LRU pool and close with their session.
- The bundle response names the session's workspace, so the project opt-out follows the session and not the runner.
- A failed MCP listing is repeated on later turns, up to three times.
