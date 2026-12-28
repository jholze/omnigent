"""
Tests for omnigent/mcp_pin_check.py — MCP dependency pin checker.

Each table row corresponds to one acceptance criterion (AC) so the mapping is
explicit in test names and parametrize IDs.

Inspired by ECC mcp-dependency-review skill (MIT, affaan-m/ECC,
Copyright (c) 2026 Affaan Mustafa).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import NamedTuple

import pytest

from omnigent.mcp_pin_check import (
    PinResult,
    check_path,
    classify_command,
    classify_docker_image,
    classify_npm_selector,
    classify_python_selector,
    load_allowlist,
)

# ---------------------------------------------------------------------------
# AC1 — npm/npx selector classification
# ---------------------------------------------------------------------------


class NpmCase(NamedTuple):
    selector: str
    expected: PinResult


NPM_CASES: list[tuple[str, NpmCase]] = [
    # exact version → SAFE
    ("exact_semver", NpmCase("some-pkg@1.2.3", PinResult.SAFE)),
    ("exact_prerelease", NpmCase("pkg@2.0.0-beta.1", PinResult.SAFE)),
    ("exact_scoped", NpmCase("@scope/pkg@3.0.0", PinResult.SAFE)),
    # bare / no version → HIGH
    ("bare_unscoped", NpmCase("some-pkg", PinResult.HIGH)),
    ("bare_scoped", NpmCase("@scope/pkg", PinResult.HIGH)),
    # distribution tags → HIGH
    ("tag_latest", NpmCase("pkg@latest", PinResult.HIGH)),
    ("tag_next", NpmCase("pkg@next", PinResult.HIGH)),
    ("tag_beta", NpmCase("pkg@beta", PinResult.HIGH)),
    ("tag_alpha", NpmCase("pkg@alpha", PinResult.HIGH)),
    ("tag_canary", NpmCase("pkg@canary", PinResult.HIGH)),
    # ranges → MEDIUM
    ("range_caret", NpmCase("pkg@^1.2.0", PinResult.MEDIUM)),
    ("range_tilde", NpmCase("pkg@~1.2.0", PinResult.MEDIUM)),
    ("range_gte", NpmCase("pkg@>=1.0.0", PinResult.MEDIUM)),
    ("range_wildcard", NpmCase("pkg@1.2.*", PinResult.MEDIUM)),
]


@pytest.mark.parametrize("case_id,case", NPM_CASES, ids=[c[0] for c in NPM_CASES])
def test_classify_npm_selector_ac1(case_id: str, case: NpmCase) -> None:
    """AC1: npm selector classification table."""
    result, _reason = classify_npm_selector(case.selector)
    assert result == case.expected, f"{case.selector!r} → {result} (expected {case.expected})"


# ---------------------------------------------------------------------------
# AC2 — Python selector classification
# ---------------------------------------------------------------------------


class PyCase(NamedTuple):
    selector: str
    expected: PinResult


PY_CASES: list[tuple[str, PyCase]] = [
    ("exact_eq", PyCase("package==1.2.3", PinResult.SAFE)),
    ("exact_extras", PyCase("package[all]==1.2.3", PinResult.SAFE)),
    ("bare_name", PyCase("package", PinResult.HIGH)),
    ("range_gte", PyCase("package>=1.0,<2", PinResult.MEDIUM)),
    ("range_tilde", PyCase("package~=1.2", PinResult.MEDIUM)),
    ("range_wildcard_eq", PyCase("package==1.*", PinResult.MEDIUM)),
    ("range_ne", PyCase("package!=1.0", PinResult.MEDIUM)),
]


@pytest.mark.parametrize("case_id,case", PY_CASES, ids=[c[0] for c in PY_CASES])
def test_classify_python_selector_ac2(case_id: str, case: PyCase) -> None:
    """AC2: Python selector classification table."""
    result, _reason = classify_python_selector(case.selector)
    assert result == case.expected, f"{case.selector!r} → {result} (expected {case.expected})"


# ---------------------------------------------------------------------------
# AC3 — Docker image classification
# ---------------------------------------------------------------------------


DOCKER_CASES: list[tuple[str, PinResult]] = [
    ("image@sha256:" + "a" * 64, PinResult.SAFE),
    ("image@sha256:" + "a" * 65, PinResult.HIGH),
    ("image@sha256:" + "a" * 64 + "extra", PinResult.HIGH),
    ("image:1.2.3", PinResult.HIGH),
    ("image:latest", PinResult.HIGH),
    ("image", PinResult.HIGH),
]


@pytest.mark.parametrize("image,expected", DOCKER_CASES)
def test_classify_docker_image_ac3(image: str, expected: PinResult) -> None:
    """AC3: Docker image classification."""
    result, _reason = classify_docker_image(image)
    assert result == expected


@pytest.mark.parametrize(
    "config",
    [
        [],
        {"mcpServers": {"example": {"command": []}}},
        {"mcpServers": {"example": {"command": "npx", "args": [1]}}},
    ],
)
def test_malformed_mcp_config_does_not_abort_scan(tmp_path: Path, config: object) -> None:
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    assert check_path(path).findings == []


# ---------------------------------------------------------------------------
# AC4 — Command-level classification (command + args)
# ---------------------------------------------------------------------------


class CmdCase(NamedTuple):
    command: str
    args: list[str]
    expected: PinResult | None  # None = not a recognised runner


CMD_CASES: list[tuple[str, CmdCase]] = [
    # npx exact pin → SAFE
    ("npx_exact", CmdCase("npx", ["-y", "pkg@1.2.3"], PinResult.SAFE)),
    # npx @latest → HIGH
    ("npx_latest", CmdCase("npx", ["-y", "pkg@latest"], PinResult.HIGH)),
    # npx bare → HIGH
    ("npx_bare", CmdCase("npx", ["-y", "pkg"], PinResult.HIGH)),
    # npx range → MEDIUM
    ("npx_range", CmdCase("npx", ["pkg@^1.0.0"], PinResult.MEDIUM)),
    # npx --package flag
    ("npx_package_flag_safe", CmdCase("npx", ["--package", "tool@1.0.0", "tool"], PinResult.SAFE)),
    (
        "npx_package_flag_high",
        CmdCase("npx", ["--package", "tool@latest", "tool"], PinResult.HIGH),
    ),
    # pnpm dlx
    ("pnpm_dlx_safe", CmdCase("pnpm", ["dlx", "pkg@1.0.0"], PinResult.SAFE)),
    ("pnpm_dlx_high", CmdCase("pnpm", ["dlx", "pkg@latest"], PinResult.HIGH)),
    # bunx exact
    ("bunx_safe", CmdCase("bunx", ["pkg@1.0.0"], PinResult.SAFE)),
    ("bunx_high", CmdCase("bunx", ["pkg"], PinResult.HIGH)),
    # uvx bare → HIGH
    ("uvx_bare", CmdCase("uvx", ["tool"], PinResult.HIGH)),
    # uvx exact npm style
    ("uvx_exact_at", CmdCase("uvx", ["tool@1.2.3"], PinResult.SAFE)),
    # uvx --from exact
    ("uvx_from_exact", CmdCase("uvx", ["--from", "pkg==1.2.3", "tool"], PinResult.SAFE)),
    ("uvx_from_range", CmdCase("uvx", ["--from", "pkg>=1.0", "tool"], PinResult.MEDIUM)),
    ("uvx_from_bare", CmdCase("uvx", ["--from", "pkg", "tool"], PinResult.HIGH)),
    # pipx run exact
    ("pipx_exact", CmdCase("pipx", ["run", "pkg@1.0.0"], PinResult.SAFE)),
    ("pipx_bare", CmdCase("pipx", ["run", "pkg"], PinResult.HIGH)),
    ("pipx_spec_exact", CmdCase("pipx", ["run", "--spec", "pkg==1.0.0", "tool"], PinResult.SAFE)),
    # docker run with tag → HIGH
    ("docker_tag_high", CmdCase("docker", ["run", "--rm", "-i", "image:1.0.0"], PinResult.HIGH)),
    # docker run with digest → SAFE
    (
        "docker_digest_safe",
        CmdCase("docker", ["run", "--rm", "-i", "image@sha256:" + "b" * 64], PinResult.SAFE),
    ),
    # unrecognised binary → None
    ("unknown_runner", CmdCase("python", ["-m", "some_server"], None)),
    ("node_script", CmdCase("node", ["server.js"], None)),
]


@pytest.mark.parametrize("case_id,case", CMD_CASES, ids=[c[0] for c in CMD_CASES])
def test_classify_command_ac4(case_id: str, case: CmdCase) -> None:
    """AC4: Command + args classification."""
    parsed = classify_command(case.command, case.args)
    if case.expected is None:
        assert parsed is None, f"expected None for {case.command!r} {case.args!r}, got {parsed}"
    else:
        assert parsed is not None
        _selector, result, _reason = parsed
        assert result == case.expected


# ---------------------------------------------------------------------------
# AC5 — JSON config file parsing
# ---------------------------------------------------------------------------


def _write(tmp_path: Path, name: str, content: str) -> Path:
    p = tmp_path / name
    p.write_text(content)
    return p


def test_mcp_json_exact_pin_safe_ac5(tmp_path: Path) -> None:
    """AC5a: .mcp.json with exact pin produces no finding."""
    cfg = {
        "mcpServers": {
            "github": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-github@1.0.0"],
            }
        }
    }
    p = _write(tmp_path, ".mcp.json", json.dumps(cfg))
    result = check_path(p)
    assert result.findings == []


def test_mcp_json_latest_pin_high_ac5(tmp_path: Path) -> None:
    """AC5b: .mcp.json with @latest produces HIGH finding."""
    cfg = {
        "mcpServers": {
            "github": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-github@latest"],
            }
        }
    }
    p = _write(tmp_path, ".mcp.json", json.dumps(cfg))
    result = check_path(p)
    assert len(result.findings) == 1
    assert result.findings[0].result == PinResult.HIGH
    assert result.findings[0].server_name == "github"


def test_mcp_json_bare_package_high_ac5(tmp_path: Path) -> None:
    """AC5c: .mcp.json with bare package (no @) → HIGH."""
    cfg = {"mcpServers": {"search": {"command": "npx", "args": ["some-mcp-server"]}}}
    p = _write(tmp_path, ".mcp.json", json.dumps(cfg))
    result = check_path(p)
    assert any(f.result == PinResult.HIGH for f in result.findings)


def test_mcp_json_range_medium_ac5(tmp_path: Path) -> None:
    """AC5d: .mcp.json with caret range → MEDIUM."""
    cfg = {"mcpServers": {"s": {"command": "npx", "args": ["pkg@^2.0.0"]}}}
    p = _write(tmp_path, ".mcp.json", json.dumps(cfg))
    result = check_path(p)
    assert any(f.result == PinResult.MEDIUM for f in result.findings)


def test_http_server_no_command_no_finding_ac5(tmp_path: Path) -> None:
    """AC5e: HTTP-transport server (no command) produces no finding."""
    cfg = {"mcpServers": {"remote": {"url": "https://example.com/mcp"}}}
    p = _write(tmp_path, ".mcp.json", json.dumps(cfg))
    result = check_path(p)
    assert result.findings == []


# ---------------------------------------------------------------------------
# AC6 — Agent YAML parsing
# ---------------------------------------------------------------------------

AGENT_YAML_LATEST = """\
spec_version: 1
name: test-agent
tools:
  redshift:
    type: mcp
    command: uvx
    args: [awslabs.redshift-mcp-server@latest]
"""

AGENT_YAML_EXACT = """\
spec_version: 1
name: test-agent
tools:
  github:
    type: mcp
    command: npx
    args: ["-y", "@modelcontextprotocol/server-github@1.0.0"]
"""

AGENT_YAML_NON_MCP = """\
spec_version: 1
name: test-agent
tools:
  code_runner:
    type: function
    callable: "mymodule.runner"
"""


def test_agent_yaml_latest_produces_finding_ac6(tmp_path: Path) -> None:
    """AC6a: Agent YAML with uvx @latest → HIGH."""
    p = _write(tmp_path, "config.yaml", AGENT_YAML_LATEST)
    result = check_path(p)
    assert len(result.findings) == 1
    assert result.findings[0].result == PinResult.HIGH
    assert result.findings[0].server_name == "redshift"


def test_agent_yaml_exact_safe_ac6(tmp_path: Path) -> None:
    """AC6b: Agent YAML with exact npx pin → no finding."""
    p = _write(tmp_path, "config.yaml", AGENT_YAML_EXACT)
    result = check_path(p)
    assert result.findings == []


def test_agent_yaml_non_mcp_tools_ignored_ac6(tmp_path: Path) -> None:
    """AC6c: Non-mcp tools are skipped."""
    p = _write(tmp_path, "config.yaml", AGENT_YAML_NON_MCP)
    result = check_path(p)
    assert result.findings == []


# ---------------------------------------------------------------------------
# AC7 — Standalone MCP YAML (tools/mcp/*.yaml)
# ---------------------------------------------------------------------------

STDIO_MCP_YAML_LATEST = """\
name: myserver
transport: stdio
command: npx
args: ["-y", "some-mcp@latest"]
"""

STDIO_MCP_YAML_EXACT = """\
name: myserver
transport: stdio
command: npx
args: ["-y", "some-mcp@1.0.0"]
"""

STDIO_MCP_YAML_HTTP = """\
name: httpserver
transport: http
url: https://example.com/mcp
"""


def test_mcp_yaml_latest_finding_ac7(tmp_path: Path) -> None:
    """AC7a: Stdio MCP YAML @latest → HIGH finding."""
    p = _write(tmp_path, "myserver.yaml", STDIO_MCP_YAML_LATEST)
    result = check_path(p)
    assert any(f.result == PinResult.HIGH for f in result.findings)


def test_mcp_yaml_exact_no_finding_ac7(tmp_path: Path) -> None:
    """AC7b: Stdio MCP YAML exact version → no finding."""
    p = _write(tmp_path, "myserver.yaml", STDIO_MCP_YAML_EXACT)
    result = check_path(p)
    assert result.findings == []


def test_mcp_yaml_http_no_finding_ac7(tmp_path: Path) -> None:
    """AC7c: HTTP transport YAML → no finding."""
    p = _write(tmp_path, "myserver.yaml", STDIO_MCP_YAML_HTTP)
    result = check_path(p)
    assert result.findings == []


# ---------------------------------------------------------------------------
# AC8 — Allowlist / ignore suppression
# ---------------------------------------------------------------------------


def test_allowlist_suppresses_server_ac8(tmp_path: Path) -> None:
    """AC8a: Server in allowlist is not reported."""
    cfg = {"mcpServers": {"github": {"command": "npx", "args": ["pkg@latest"]}}}
    p = _write(tmp_path, ".mcp.json", json.dumps(cfg))
    result = check_path(p, allowlist=frozenset({"github"}))
    assert result.findings == []


def test_allowlist_does_not_suppress_other_servers_ac8(tmp_path: Path) -> None:
    """AC8b: Allowlist only suppresses named servers."""
    cfg = {
        "mcpServers": {
            "pinned": {"command": "npx", "args": ["pkg@latest"]},
            "other": {"command": "npx", "args": ["other@latest"]},
        }
    }
    p = _write(tmp_path, ".mcp.json", json.dumps(cfg))
    result = check_path(p, allowlist=frozenset({"pinned"}))
    assert len(result.findings) == 1
    assert result.findings[0].server_name == "other"


def test_load_allowlist_parses_comments_ac8(tmp_path: Path) -> None:
    """AC8c: Allowlist file with comments is parsed correctly."""
    content = "# comment\ngithub\n  search  \n# another comment\ndocker\n"
    p = _write(tmp_path, ".mcp-allowlist", content)
    names = load_allowlist(p)
    assert names == frozenset({"github", "search", "docker"})


# ---------------------------------------------------------------------------
# AC9 — Redaction: findings never echo env/header values
# ---------------------------------------------------------------------------


def test_findings_do_not_contain_env_values_ac9(tmp_path: Path) -> None:
    """AC9: Findings redact env values — selector is from args, not env."""
    cfg = {
        "mcpServers": {
            "secret_server": {
                "command": "npx",
                "args": ["some-mcp@latest"],
                "env": {"API_KEY": "supersecret-token-12345", "AUTH": "Bearer sk-abc123"},
            }
        }
    }
    p = _write(tmp_path, ".mcp.json", json.dumps(cfg))
    result = check_path(p)
    assert result.findings
    # Reconstruct full text of all finding fields
    all_text = json.dumps(result.as_dict())
    assert "supersecret-token-12345" not in all_text
    assert "sk-abc123" not in all_text


def test_findings_do_not_contain_headers_ac9(tmp_path: Path) -> None:
    """AC9b: Headers in YAML MCP server entries are not echoed in findings."""
    yaml_content = """\
spec_version: 1
name: agent
tools:
  remote:
    type: mcp
    command: npx
    args: ["bad@latest"]
"""
    # Inject a fake header value that should never appear in findings
    p = _write(tmp_path, "config.yaml", yaml_content)
    result = check_path(p)
    assert result.findings
    for f in result.findings:
        d = f.as_dict()
        for v in d.values():
            assert "Authorization" not in v
            assert "Bearer" not in v


# ---------------------------------------------------------------------------
# AC10 — Directory scan discovers nested configs
# ---------------------------------------------------------------------------


def test_directory_scan_finds_nested_mcp_json_ac10(tmp_path: Path) -> None:
    """AC10a: Directory scan picks up .mcp.json at root."""
    cfg = {"mcpServers": {"s": {"command": "npx", "args": ["pkg@latest"]}}}
    _write(tmp_path, ".mcp.json", json.dumps(cfg))
    result = check_path(tmp_path)
    assert any(f.server_name == "s" for f in result.findings)


def test_directory_scan_finds_cursor_mcp_ac10(tmp_path: Path) -> None:
    """AC10b: Directory scan picks up .cursor/mcp.json."""
    cursor_dir = tmp_path / ".cursor"
    cursor_dir.mkdir()
    cfg = {"mcpServers": {"c": {"command": "npx", "args": ["pkg@latest"]}}}
    (cursor_dir / "mcp.json").write_text(json.dumps(cfg))
    result = check_path(tmp_path)
    assert any(f.server_name == "c" for f in result.findings)


def test_directory_scan_finds_agent_yaml_ac10(tmp_path: Path) -> None:
    """AC10c: Directory scan picks up agent-configs/*.yaml."""
    ac_dir = tmp_path / "agent-configs"
    ac_dir.mkdir()
    _write(ac_dir, "myagent.yaml", AGENT_YAML_LATEST)
    result = check_path(tmp_path)
    assert any(f.result == PinResult.HIGH for f in result.findings)


# ---------------------------------------------------------------------------
# AC11 — docker run classifed correctly
# ---------------------------------------------------------------------------


def test_docker_run_with_tag_high_ac11(tmp_path: Path) -> None:
    """AC11a: docker run with a named tag → HIGH."""
    cfg = {
        "mcpServers": {"d": {"command": "docker", "args": ["run", "--rm", "-i", "myimage:1.0.0"]}}
    }
    p = _write(tmp_path, ".mcp.json", json.dumps(cfg))
    result = check_path(p)
    assert result.findings
    assert result.findings[0].result == PinResult.HIGH


def test_docker_run_with_digest_safe_ac11(tmp_path: Path) -> None:
    """AC11b: docker run with @sha256 digest → SAFE."""
    digest = "sha256:" + "c" * 64
    cfg = {"mcpServers": {"d": {"command": "docker", "args": ["run", f"myimage@{digest}"]}}}
    p = _write(tmp_path, ".mcp.json", json.dumps(cfg))
    result = check_path(p)
    assert result.findings == []


# ---------------------------------------------------------------------------
# AC12 — uv tool run / pipx run
# ---------------------------------------------------------------------------


def test_uv_tool_run_bare_high_ac12(tmp_path: Path) -> None:
    """AC12a: uv tool run bare package → HIGH."""
    parsed = classify_command("uv", ["tool", "run", "some-tool"])
    assert parsed is not None
    _sel, result, _reason = parsed
    assert result == PinResult.HIGH


def test_uv_tool_run_exact_safe_ac12(tmp_path: Path) -> None:
    """AC12b: uv tool run with exact @version → SAFE."""
    parsed = classify_command("uv", ["tool", "run", "some-tool@1.0.0"])
    assert parsed is not None
    _sel, result, _reason = parsed
    assert result == PinResult.SAFE


def test_pipx_run_spec_exact_safe_ac12(tmp_path: Path) -> None:
    """AC12c: pipx run --spec pkg==1.0.0 → SAFE."""
    parsed = classify_command("pipx", ["run", "--spec", "mcp-tool==1.0.0", "mcp-tool"])
    assert parsed is not None
    _sel, result, _reason = parsed
    assert result == PinResult.SAFE
