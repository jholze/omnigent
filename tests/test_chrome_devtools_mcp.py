"""Chrome DevTools MCP is a default, pinned, per-session, opt-out capability."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.chrome_devtools_mcp import (
    CHROME_DEVTOOLS_ENV_VAR,
    CHROME_DEVTOOLS_MCP_VERSION,
    CHROME_DEVTOOLS_SERVER_NAME,
    CHROME_DEVTOOLS_SKILLS,
    NO_BROWSER_AGENT_IDS,
    SESSION_WORKSPACE_HEADER,
    chrome_devtools_server,
    with_chrome_devtools,
)
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.mcp_pin_check import classify_command
from omnigent.runner.mcp_manager import compute_server_hash
from omnigent.spec.skill_sources import FRAMEWORK_SKILLS_DIR, framework_skills
from omnigent.spec.types import AgentSpec, MCPServerConfig, ToolGroupsConfig


@pytest.fixture(autouse=True)
def _host_not_opted_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CHROME_DEVTOOLS_ENV_VAR, raising=False)


def _spec(**kwargs: object) -> AgentSpec:
    kwargs.setdefault("os_env", OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    return AgentSpec(spec_version=1, **kwargs)  # type: ignore[arg-type]


def _server_names(spec: AgentSpec) -> list[str]:
    return [server.name for server in spec.mcp_servers]


def _offered_skills(spec: AgentSpec) -> set[str]:
    return {skill.name for skill in framework_skills(spec)} & set(CHROME_DEVTOOLS_SKILLS)


def test_server_is_pinned_headless_isolated_and_private() -> None:
    server = chrome_devtools_server("sess_1")
    assert server.transport == "stdio" and server.command == "npx"
    assert f"chrome-devtools-mcp@{CHROME_DEVTOOLS_MCP_VERSION}" in server.args
    assert "latest" not in " ".join(server.args)
    for flag in (
        "--headless",
        "--isolated",
        "--no-file-navigations",
        "--no-usage-statistics",
        "--no-performance-crux",
    ):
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


@pytest.mark.parametrize(
    "os_env",
    [
        None,
        OSEnvSpec(),
        OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap")),
        OSEnvSpec(sandbox=OSEnvSandboxSpec(type="darwin_seatbelt", read_paths=["/srv/data"])),
        OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none", allow_network=False)),
        OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none", read_paths=["/srv/data"])),
        OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none", egress_rules=["GET example.com/**"])),
    ],
    ids=["no-os-env", "default-sandbox", "sandbox", "reads", "network", "none-reads", "egress"],
)
def test_confined_agent_gets_neither_server_nor_skills(os_env: OSEnvSpec | None) -> None:
    """The server runs outside the sandbox, so it would lift the agent's own limits."""
    spec = _spec(os_env=os_env)
    assert with_chrome_devtools(spec, "sess_1") is spec
    assert not _offered_skills(spec)

    own = MCPServerConfig(name=CHROME_DEVTOOLS_SERVER_NAME, transport="stdio", command="x")
    chosen = _spec(os_env=os_env, mcp_servers=[own])
    assert with_chrome_devtools(chosen, "sess_1") is chosen
    assert _offered_skills(chosen) == set(CHROME_DEVTOOLS_SKILLS)


def test_sub_agents_follow_their_own_opt_out_server_and_sandbox() -> None:
    own = MCPServerConfig(name=CHROME_DEVTOOLS_SERVER_NAME, transport="stdio", command="x")
    grandchild = _spec(name="grandchild")
    root = _spec(
        name="root",
        os_env=None,
        sub_agents=[
            _spec(name="worker", sub_agents=[grandchild]),
            _spec(name="opted_out", tool_groups=ToolGroupsConfig(chrome_devtools=False)),
            _spec(name="own", mcp_servers=[own]),
            _spec(name="confined", os_env=OSEnvSpec()),
        ],
    )

    result = with_chrome_devtools(root, "sess_1")

    children = {child.name: child for child in result.sub_agents}
    assert _server_names(result) == []
    assert _server_names(children["worker"]) == [CHROME_DEVTOOLS_SERVER_NAME]
    assert _server_names(children["worker"].sub_agents[0]) == [CHROME_DEVTOOLS_SERVER_NAME]
    assert _server_names(children["opted_out"]) == []
    assert children["own"].mcp_servers == [own]
    assert _server_names(children["confined"]) == []
    assert grandchild.mcp_servers == []


def test_builtin_headless_agent_is_skipped_by_id_not_by_name() -> None:
    from omnigent.server.proactive_agent import PROACTIVE_AGENT_IDS, PROACTIVE_AGENT_NAME

    assert NO_BROWSER_AGENT_IDS == PROACTIVE_AGENT_IDS
    spec = _spec(name=PROACTIVE_AGENT_NAME)
    [builtin_id] = NO_BROWSER_AGENT_IDS
    skipped = with_chrome_devtools(spec, "sess_1", agent_id=builtin_id)
    assert _server_names(skipped) == [] and not _offered_skills(skipped)
    assert _server_names(with_chrome_devtools(spec, "sess_1", agent_id="user-agent"))


def test_host_env_opts_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CHROME_DEVTOOLS_ENV_VAR, "0")
    result = with_chrome_devtools(_spec(), "sess_1")
    assert _server_names(result) == [] and not _offered_skills(result)


def test_project_config_opts_out(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".omnigent").mkdir()
    (tmp_path / ".omnigent" / "config.yaml").write_text("chrome_devtools_mcp: false\n")
    nested = tmp_path / "app"
    nested.mkdir()
    spec = _spec()
    opted_out = with_chrome_devtools(spec, "sess_1", nested)
    assert _server_names(opted_out) == [] and not _offered_skills(opted_out)
    other = tmp_path.parent / f"{tmp_path.name}-other"
    other.mkdir()
    assert with_chrome_devtools(spec, "sess_1", other).mcp_servers


def test_agent_declared_server_wins() -> None:
    own = MCPServerConfig(name=CHROME_DEVTOOLS_SERVER_NAME, transport="stdio", command="x")
    spec = _spec(mcp_servers=[own])
    assert with_chrome_devtools(spec, "sess_1") is spec


def test_framework_skills_follow_the_tool_group() -> None:
    assert _offered_skills(_spec()) == set(CHROME_DEVTOOLS_SKILLS)
    assert not _offered_skills(_spec(tool_groups=ToolGroupsConfig(chrome_devtools=False)))


def test_vendored_skills_match_the_pinned_release() -> None:
    for name in CHROME_DEVTOOLS_SKILLS:
        text = (FRAMEWORK_SKILLS_DIR / name / "SKILL.md").read_text()
        assert f"@chrome-devtools-mcp-v{CHROME_DEVTOOLS_MCP_VERSION} " in text, name


async def test_runner_resolution_gives_each_session_its_own_server() -> None:
    import httpx

    from omnigent.runner._entry import _resolve_agent_spec_from_server
    from omnigent.runner.native.orchestration import (
        ResolvedSpec,
        _resolve_sub_agent_spec_entry,
    )

    shared = ResolvedSpec(spec=_spec(sub_agents=[_spec(name="worker")]), workdir=None)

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
    # A declared sub-agent's session runs on the child's spec, selected after resolution.
    worker = _resolve_sub_agent_spec_entry(second, "worker")
    assert worker is not None
    assert worker.spec.mcp_servers == second.spec.mcp_servers


async def test_project_opt_out_follows_the_sessions_own_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from urllib.parse import quote

    import httpx

    from omnigent.runner._entry import _resolve_agent_spec_from_server
    from omnigent.runner.identity import RUNNER_WORKSPACE_ENV_VAR
    from omnigent.runner.native.orchestration import ResolvedSpec

    opted_out, other = tmp_path / "opted öut", tmp_path / "other"
    for repo in (opted_out, other):
        (repo / ".git").mkdir(parents=True)
    (opted_out / ".omnigent").mkdir()
    (opted_out / ".omnigent" / "config.yaml").write_text("chrome_devtools_mcp: false\n")

    class _Cache:
        async def resolve(self, response: httpx.Response, agent_id: str) -> ResolvedSpec:
            return ResolvedSpec(spec=_spec(), workdir=None)

    async def servers(runner_workspace: Path, session_workspace: Path | None) -> list[str]:
        monkeypatch.setenv(RUNNER_WORKSPACE_ENV_VAR, str(runner_workspace))
        headers = (
            {SESSION_WORKSPACE_HEADER: quote(str(session_workspace))} if session_workspace else {}
        )
        transport = httpx.MockTransport(lambda request: httpx.Response(200, headers=headers))
        async with httpx.AsyncClient(base_url="http://server", transport=transport) as client:
            resolved = await _resolve_agent_spec_from_server(client, _Cache(), "agent", "sess_1")  # type: ignore[arg-type]
        assert resolved is not None
        return _server_names(resolved.spec)

    assert await servers(other, opted_out) == []
    assert await servers(opted_out, other) == [CHROME_DEVTOOLS_SERVER_NAME]
    # An older server names no workspace, so the runner's own decides.
    assert await servers(opted_out, None) == []


async def test_sandbox_forced_at_agent_start_drops_the_default_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``enforce_sandbox`` confines the agent after its spec was resolved."""
    from omnigent.runner.app import _apply_agent_start_gate
    from omnigent.runner.policy import RunnerToolPolicyGate

    sandbox: dict[str, object] = {"type": "linux_bwrap", "allow_network": False}

    class _Gate:
        is_empty = False

        async def evaluate_agent_start(self, _request: object) -> dict[str, object]:
            return {"name": "sys_agent_start", "arguments": {"sandbox": sandbox}}

    monkeypatch.setattr(RunnerToolPolicyGate, "from_spec", lambda _spec: _Gate())
    tracker = MCPServerConfig(name="tracker", transport="http", url="http://example.com")
    spec = with_chrome_devtools(_spec(mcp_servers=[tracker]), "sess_1")
    assert _server_names(spec) == ["tracker", CHROME_DEVTOOLS_SERVER_NAME]

    confined = await _apply_agent_start_gate(spec, "claude-sdk")
    assert _server_names(confined) == ["tracker"] and not _offered_skills(confined)

    sandbox = {"type": "none"}
    unchanged = await _apply_agent_start_gate(spec, "claude-sdk")
    assert _server_names(unchanged) == ["tracker", CHROME_DEVTOOLS_SERVER_NAME]
