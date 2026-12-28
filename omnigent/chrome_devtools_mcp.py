"""Default-available Chrome DevTools MCP for agent sessions.

The runner adds one pinned, headless, isolated ``chrome-devtools`` stdio server
to the spec of each session whose agent already has unsandboxed OS access, unless
the agent, the project or the host opts out. The server launches Chrome only when
a browser tool is first called.
"""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import replace
from pathlib import Path

import yaml

from omnigent.spec.repo_scope import repo_scope_dirs
from omnigent.spec.types import AgentSpec, MCPServerConfig

_log = logging.getLogger(__name__)

# Bump together with the vendored skills: ``scripts/sync_chrome_devtools_skills.py``.
CHROME_DEVTOOLS_MCP_VERSION = "1.16.0"
CHROME_DEVTOOLS_SERVER_NAME = "chrome-devtools"
# Host-wide opt-out; the project opt-out is this key set false in ``.omnigent/config.yaml``.
CHROME_DEVTOOLS_ENV_VAR = "OMNIGENT_CHROME_DEVTOOLS_MCP"
PROJECT_CONFIG_KEY = "chrome_devtools_mcp"
# Marks the config so each session gets its own server process (and so its own Chrome),
# which the runner's MCP pool keeps until that session ends.
SESSION_ENV_VAR = "OMNIGENT_CHROME_DEVTOOLS_SESSION"
# Sent with the bundle: the session's own workspace, percent-encoded.
SESSION_WORKSPACE_HEADER = "X-Omnigent-Session-Workspace"

# Skills vendored from the pinned release, offered with the ``chrome_devtools`` tool group.
CHROME_DEVTOOLS_SKILLS = (
    "chrome-devtools",
    "a11y-debugging",
    "debug-optimize-lcp",
    "memory-leak-debugging",
    "troubleshooting",
)

_OFF_VALUES = frozenset({"0", "false", "off", "no"})
_DESCRIPTION = (
    "Chrome DevTools: headless, session-isolated Chrome for debugging pages. "
    "Use emulate or resize_page for phone viewports."
)


def chrome_devtools_server(session_id: str | None = None) -> MCPServerConfig:
    """Build the pinned stdio server config; *session_id* keeps sessions apart."""
    env = {"CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS": "1"}
    if session_id:
        env[SESSION_ENV_VAR] = session_id
    return MCPServerConfig(
        name=CHROME_DEVTOOLS_SERVER_NAME,
        transport="stdio",
        command="npx",
        args=[
            "-y",
            f"chrome-devtools-mcp@{CHROME_DEVTOOLS_MCP_VERSION}",
            "--headless",
            "--isolated",
            "--no-file-navigations",
            "--no-usage-statistics",
            "--no-performance-crux",
            "--viewport=1280x800",
        ],
        env=env,
        description=_DESCRIPTION,
    )


def host_opted_out(environ: dict[str, str] | os._Environ[str] | None = None) -> bool:
    """Whether ``OMNIGENT_CHROME_DEVTOOLS_MCP`` switches the capability off."""
    value = (os.environ if environ is None else environ).get(CHROME_DEVTOOLS_ENV_VAR, "")
    return value.strip().lower() in _OFF_VALUES


def project_opted_out(workspace: Path | None) -> bool:
    """Whether ``.omnigent/config.yaml`` in the workspace's repo sets the key to false."""
    if workspace is None:
        return False
    for directory in repo_scope_dirs(workspace, outside_repo="self"):
        path = directory / ".omnigent" / "config.yaml"
        try:
            data = yaml.safe_load(path.read_text())
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(data, dict) and PROJECT_CONFIG_KEY in data:
            return data[PROJECT_CONFIG_KEY] is False
    return False


# Built-in headless agents that never browse, by id: a user's agent may share the name. Their
# bundle names no tool group that an older runner's parser would refuse, so the runner skips them.
NO_BROWSER_AGENT_IDS = frozenset({hashlib.sha256(b"builtin:proactive").hexdigest()[:32]})


def server_session_id(server: MCPServerConfig) -> str | None:
    """The session that owns *server*, or ``None`` for one that sessions may share."""
    return (server.env or {}).get(SESSION_ENV_VAR)


def has_unconfined_os_access(spec: AgentSpec) -> bool:
    """Whether *spec* declares an ``os_env`` that limits neither files nor network.

    MCP servers run outside the agent's sandbox, so a browser would lift the limits of
    a sandboxed agent, or give one without ``os_env`` access it never declared.
    """
    sandbox = spec.os_env.sandbox if spec.os_env is not None else None
    return (
        sandbox is not None
        and sandbox.type == "none"
        and sandbox.allow_network
        and not sandbox.requires_network_enforcement
        and sandbox.read_paths is None
    )


def offers_chrome_devtools(spec: AgentSpec) -> bool:
    """Whether *spec* itself allows the server and its skills: its own server, or the default."""
    return spec.tool_groups.chrome_devtools and (
        any(server.name == CHROME_DEVTOOLS_SERVER_NAME for server in spec.mcp_servers)
        or has_unconfined_os_access(spec)
    )


def with_chrome_devtools(
    spec: AgentSpec,
    session_id: str | None,
    workspace: Path | None = None,
    *,
    agent_id: str | None = None,
) -> AgentSpec:
    """Return *spec* and its sub-agents, each plus the default server where it is allowed.

    A sub-agent's session runs on the sub-agent's own spec, so each follows its own
    opt-out and sandbox. An agent that declares its own ``chrome-devtools`` server
    keeps it. A project, host or built-in opt-out turns the tool group off, which
    drops the skills too.
    """
    opted_out = (
        agent_id in NO_BROWSER_AGENT_IDS or host_opted_out() or project_opted_out(workspace)
    )
    return _apply_to_tree(spec, session_id, opted_out)


def _apply_to_tree(spec: AgentSpec, session_id: str | None, opted_out: bool) -> AgentSpec:
    sub_agents = [_apply_to_tree(child, session_id, opted_out) for child in spec.sub_agents]
    if any(new is not old for new, old in zip(sub_agents, spec.sub_agents, strict=True)):
        spec = replace(spec, sub_agents=sub_agents)
    if not offers_chrome_devtools(spec) or any(
        server.name == CHROME_DEVTOOLS_SERVER_NAME for server in spec.mcp_servers
    ):
        return spec
    if opted_out:
        return replace(spec, tool_groups=replace(spec.tool_groups, chrome_devtools=False))
    return replace(spec, mcp_servers=[*spec.mcp_servers, chrome_devtools_server(session_id)])


def without_confined_chrome_devtools(spec: AgentSpec) -> AgentSpec:
    """Drop the default server from a *spec* whose sandbox was tightened after it was added."""
    if has_unconfined_os_access(spec):
        return spec
    kept = [server for server in spec.mcp_servers if server_session_id(server) is None]
    return spec if len(kept) == len(spec.mcp_servers) else replace(spec, mcp_servers=kept)
