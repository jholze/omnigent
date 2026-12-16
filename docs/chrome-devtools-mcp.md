# Chrome DevTools MCP

Every agent session gets the [Chrome DevTools MCP](https://github.com/ChromeDevTools/chrome-devtools-mcp)
server by default, so an agent can open a page, read console and network
output, take a snapshot, run a performance trace or emulate a phone in any
project. It does not replace Playwright for scripted GUI tests, and it does not
use the desktop app's embedded browser (the `browser_*` tools).

## What runs

The runner adds one `chrome-devtools` stdio server to each session's spec
(`omnigent/chrome_devtools_mcp.py`, hooked in `_resolve_agent_spec_from_server`):

```
npx -y chrome-devtools-mcp@1.16.0 --headless --isolated \
    --no-usage-statistics --no-performance-crux --viewport=1280x800
```

- **Pinned.** `CHROME_DEVTOOLS_MCP_VERSION` is an exact version, never `@latest`.
  `omnigent mcp-check` classifies the command as pinned.
- **Lazy.** The server process starts when the session lists its MCP tools;
  Chrome starts only when a tool needs the browser (for example `new_page`).
- **Isolated.** `--isolated` gives each server a temporary profile that is deleted
  when it exits, and the session id is part of the server's config, so sessions
  never share a server, profile or cookies, even in the same project.
- **Private.** Google usage statistics and CrUX lookups are off.
- **Phone viewport.** Use `emulate` (for example `viewport: "390x844x3,mobile,touch"`)
  or `resize_page`.

## Skills

The official skills `chrome-devtools`, `a11y-debugging`, `debug-optimize-lcp`,
`memory-leak-debugging` and `troubleshooting` ship under
`omnigent/resources/skills/` and are offered with the `chrome_devtools` tool
group. Each carries a marker naming the release it came from; a test fails when
the marker and the pin differ.

## Upgrading the pin

1. Change `CHROME_DEVTOOLS_MCP_VERSION`.
2. Run `uv run python scripts/sync_chrome_devtools_skills.py`.
3. Commit the code and the refreshed skills together.

## Opting out

The default is on. The server is not added when any of these hold:

| Scope | How |
|---|---|
| Agent | `tool_groups: {chrome_devtools: false}` in the agent YAML |
| Project | `chrome_devtools_mcp: false` in `.omnigent/config.yaml` (the nearest one within the workspace's repository wins) |
| Host | `OMNIGENT_CHROME_DEVTOOLS_MCP=0` (also `false`, `off`, `no`) in the runner's environment |

An agent that declares its own `chrome-devtools` MCP server keeps it unchanged.

## Requirements

Node `^20.19 || ^22.12 || >=23` and a Chrome install on the runner host. If
either is missing the server fails to connect and the session continues
without the tools (the failure appears in the runner log).
