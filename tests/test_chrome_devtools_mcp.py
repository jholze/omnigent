"""Chrome DevTools MCP is a default, pinned, per-session, opt-out capability."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.chrome_devtools_mcp import (
    CHROME_DEVTOOLS_ENV_VAR,
    CHROME_DEVTOOLS_MCP_VERSION,
    CHROME_DEVTOOLS_SERVER_NAME,
    CHROME_DEVTOOLS_SKILLS,
    chrome_devtools_server,
    with_chrome_devtools,
)
from omnigent.mcp_pin_check import classify_command
from omnigent.runner.mcp_manager import compute_server_hash
from omnigent.spec.skill_sources import FRAMEWORK_SKILLS_DIR, framework_skills
from omnigent.spec.types import AgentSpec, MCPServerConfig, ToolGroupsConfig


@pytest.fixture(autouse=True)
def _host_not_opted_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CHROME_DEVTOOLS_ENV_VAR, raising=False)


def _spec(**kwargs: object) -> AgentSpec:
    return AgentSpec(spec_version=1, **kwargs)  # type: ignore[arg-type]


def test_server_is_pinned_headless_isolated_and_private() -> None:
    server = chrome_devtools_server("sess_1")
    assert server.transport == "stdio" and server.command == "npx"
    assert f"chrome-devtools-mcp@{CHROME_DEVTOOLS_MCP_VERSION}" in server.args
    assert "latest" not in " ".join(server.args)
    for flag in ("--headless", "--isolated", "--no-usage-statistics", "--no-performance-crux"):
        assert flag in server.args
    assert server.env["CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS"] == "1"
    assert not any(arg.startswith(("--userDataDir", "--browserUrl")) for arg in server.args)


def test_server_passes_the_repo_mcp_pin_check() -> None:
    server = chrome_devtools_server()
    classified = classify_command(server.command or "", server.args)
    assert classified is not None and classified[1].name == "SAFE"


def test_added_by_default_and_distinct_per_session() -> None:
    first = with_chrome_devtools(_spec(), "sess_1").mcp_servers
    second = with_chrome_devtools(_spec(), "sess_2").mcp_servers
    assert [server.name for server in first] == [CHROME_DEVTOOLS_SERVER_NAME]
    assert compute_server_hash(first[0]) != compute_server_hash(second[0])
    assert compute_server_hash(first[0]) == compute_server_hash(
        with_chrome_devtools(_spec(), "sess_1").mcp_servers[0]
    )


def test_cached_spec_is_not_mutated() -> None:
    spec = _spec()
    with_chrome_devtools(spec, "sess_1")
    assert spec.mcp_servers == []


def test_agent_tool_group_opts_out() -> None:
    spec = _spec(tool_groups=ToolGroupsConfig(chrome_devtools=False))
    assert with_chrome_devtools(spec, "sess_1") is spec


def test_host_env_opts_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CHROME_DEVTOOLS_ENV_VAR, "0")
    spec = _spec()
    assert with_chrome_devtools(spec, "sess_1") is spec


def test_project_config_opts_out(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".omnigent").mkdir()
    (tmp_path / ".omnigent" / "config.yaml").write_text("chrome_devtools_mcp: false\n")
    nested = tmp_path / "app"
    nested.mkdir()
    spec = _spec()
    assert with_chrome_devtools(spec, "sess_1", nested) is spec
    other = tmp_path.parent / f"{tmp_path.name}-other"
    other.mkdir()
    assert with_chrome_devtools(spec, "sess_1", other).mcp_servers


def test_agent_declared_server_wins() -> None:
    own = MCPServerConfig(name=CHROME_DEVTOOLS_SERVER_NAME, transport="stdio", command="x")
    spec = _spec(mcp_servers=[own])
    assert with_chrome_devtools(spec, "sess_1") is spec


def test_framework_skills_follow_the_tool_group() -> None:
    offered = {skill.name for skill in framework_skills(_spec())}
    assert set(CHROME_DEVTOOLS_SKILLS) <= offered
    off = {
        skill.name
        for skill in framework_skills(_spec(tool_groups=ToolGroupsConfig(chrome_devtools=False)))
    }
    assert not set(CHROME_DEVTOOLS_SKILLS) & off


def test_vendored_skills_match_the_pinned_release() -> None:
    for name in CHROME_DEVTOOLS_SKILLS:
        text = (FRAMEWORK_SKILLS_DIR / name / "SKILL.md").read_text()
        assert f"@chrome-devtools-mcp-v{CHROME_DEVTOOLS_MCP_VERSION} " in text, name


async def test_runner_resolution_gives_each_session_its_own_server() -> None:
    import httpx

    from omnigent.runner._entry import _resolve_agent_spec_from_server
    from omnigent.runner.native.orchestration import ResolvedSpec

    shared = ResolvedSpec(spec=_spec(), workdir=None)

    class _Cache:
        async def resolve(self, response: httpx.Response, agent_id: str) -> ResolvedSpec:
            return shared

    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    async with httpx.AsyncClient(base_url="http://server", transport=transport) as client:
        first = await _resolve_agent_spec_from_server(client, _Cache(), "agent", "sess_1")  # type: ignore[arg-type]
        second = await _resolve_agent_spec_from_server(client, _Cache(), "agent", "sess_2")  # type: ignore[arg-type]

    assert shared.spec.mcp_servers == []
    assert first is not None and second is not None
    assert compute_server_hash(first.spec.mcp_servers[0]) != compute_server_hash(
        second.spec.mcp_servers[0]
    )
