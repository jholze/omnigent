"""Default-available Chrome DevTools MCP for agent sessions.

The runner adds one pinned, headless, isolated ``chrome-devtools`` stdio server
to every session spec unless the agent, the project or the host opts out. The
server launches Chrome only when a browser tool is first called.
"""

from __future__ import annotations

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
# Marks the config so each session gets its own server process (and so its own Chrome).
SESSION_ENV_VAR = "OMNIGENT_CHROME_DEVTOOLS_SESSION"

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


# Built-in headless agents that never browse. Their bundle is served to older runners that reject
# unknown tool groups, so the group cannot be turned off in YAML; the runner skips them by name.
NO_BROWSER_AGENT_NAMES = frozenset({"proactive"})


def with_chrome_devtools(
    spec: AgentSpec, session_id: str | None, workspace: Path | None = None
) -> AgentSpec:
    """Return *spec* plus the Chrome DevTools server unless something opts out.

    An agent that declares its own ``chrome-devtools`` server keeps it untouched.
    """
    if (
        not spec.tool_groups.chrome_devtools
        or spec.name in NO_BROWSER_AGENT_NAMES
        or host_opted_out()
        or project_opted_out(workspace)
        or any(server.name == CHROME_DEVTOOLS_SERVER_NAME for server in spec.mcp_servers)
    ):
        return spec
    return replace(spec, mcp_servers=[*spec.mcp_servers, chrome_devtools_server(session_id)])
