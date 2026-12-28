# Chrome DevTools MCP

Every agent and declared sub-agent with unsandboxed OS access gets the
[Chrome DevTools MCP](https://github.com/ChromeDevTools/chrome-devtools-mcp)
server by default, so it can open a page, read console and network output, take
a snapshot, run a performance trace or emulate a phone in any project. It does not replace Playwright for scripted GUI tests, and it does not
use the desktop app's embedded browser (the `browser_*` tools).

## What runs

The runner adds one `chrome-devtools` stdio server to each session's spec
(`omnigent/chrome_devtools_mcp.py`, hooked in `_resolve_agent_spec_from_server`),
and to each of its sub-agents' specs:

```
npx -y chrome-devtools-mcp@1.16.0 --headless --isolated \
    --no-file-navigations --no-usage-statistics --no-performance-crux --viewport=1280x800
```

- **Pinned.** `CHROME_DEVTOOLS_MCP_VERSION` is an exact version, never `@latest`.
  `omnigent mcp-check` classifies the command as pinned.
- **Lazy.** The server process starts when the session lists its MCP tools;
  Chrome starts only when a tool needs the browser (for example `new_page`).
- **Isolated.** `--isolated` gives each server a temporary profile that is deleted
  when it exits, and the session id is part of the server's config, so sessions
  never share a server, profile or cookies, even in the same project.
- **Kept for the session.** The server and its open pages stay until the session is
  archived, stopped or deleted. They take no slot in the runner's pool of eight shared
  MCP specs, so many sessions neither lose their pages nor close another agent's
  Playwright server. Each open session holds its own server process.
- **Private.** Google usage statistics and CrUX lookups are off.
- **Phone viewport.** Use `emulate` (for example `viewport: "390x844x3,mobile,touch"`)
  or `resize_page`.

## Which agents get it

MCP servers run outside an agent's sandbox, so a default browser would lift the
limits its author set. The server is added only when the agent's `os_env` limits
neither files nor network: `sandbox.type: none` with network access and without
`read_paths` or egress rules. All built-in coding agents declare that. An agent with
a sandbox, or without `os_env`, gets neither the server nor its skills, and a sandbox
forced by the `enforce_sandbox` policy removes both. Each sub-agent is judged by its
own `os_env`.

To give such an agent a browser anyway, declare a `chrome-devtools` server under its
MCP servers.

`--no-file-navigations` refuses `file:` URLs. It is not a filesystem sandbox.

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
| Project | `chrome_devtools_mcp: false` in `.omnigent/config.yaml` (the nearest one within the repository of the session's workspace wins) |
| Host | `OMNIGENT_CHROME_DEVTOOLS_MCP=0` (also `false`, `off`, `no`) in the runner's environment |

An opt-out removes the skills too. An agent that declares its own `chrome-devtools`
MCP server keeps it unchanged. The built-in proactive agent never gets the server.

## Requirements

Node `^20.19 || ^22.12 || >=23` and a Chrome install on the runner host. If
either is missing the server fails to connect and the session continues
without the tools (the failure appears in the runner log). The first start downloads
the package; when that outlasts the tool listing, later turns list the tools again.
