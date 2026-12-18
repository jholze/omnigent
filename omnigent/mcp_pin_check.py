"""
MCP dependency pin checker.

Scans MCP server configurations for mutable (unpinned) package runners and
classifies each reference as SAFE, HIGH, MEDIUM, or REVIEW.

Supported config formats:
- Agent YAML (spec_version 1): top-level ``tools:`` block with ``type: mcp``
- Standalone MCP YAML: ``tools/mcp/*.yaml`` with ``transport: stdio``
- JSON config: ``.mcp.json``, ``.cursor/mcp.json``, ``.vscode/mcp.json``, etc.
  with a top-level ``mcpServers`` mapping

Inspired by ECC mcp-dependency-review skill (MIT, affaan-m/ECC,
Copyright (c) 2026 Affaan Mustafa). Design and code re-implemented from scratch.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Classification result
# ---------------------------------------------------------------------------


class PinResult(str, Enum):
    SAFE = "SAFE"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    REVIEW = "REVIEW"


# ---------------------------------------------------------------------------
# Individual finding
# ---------------------------------------------------------------------------


@dataclass
class Finding:
    """One unpinned or unclassifiable package reference."""

    config_path: str
    server_name: str
    selector: str
    result: PinResult
    reason: str
    runner: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "config": self.config_path,
            "server": self.server_name,
            "selector": self.selector,
            "result": self.result.value,
            "reason": self.reason,
            "runner": self.runner,
        }


# ---------------------------------------------------------------------------
# Selector classification
# ---------------------------------------------------------------------------

# npm/npx distribution tags (not version numbers)
_NPM_TAG_RE = re.compile(
    r"^(?:latest|next|beta|alpha|canary|rc|stable|edge|nightly|experimental|dev)$",
    re.IGNORECASE,
)
# Exact semver: digits, dots, optional pre-release (+metadata ignored)
_NPM_EXACT_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?(?:\+[A-Za-z0-9._-]+)?$")
# Ranges: starts with ^ ~ >= <= > < = * or is x.y.* etc.
_NPM_RANGE_RE = re.compile(r"^[\^~><=*]|^\d+\.\d+\.\*$")

# Python exact: pkg==1.2.3 (not wildcard equality like ==1.*)
_PY_EXACT_RE = re.compile(r"^[A-Za-z0-9._-]+(?:\[.*\])?==\d+(?:\.\d+)*$")
# Python ranges: >=, <=, >, <, ~=, !=, ==N.*
_PY_RANGE_RE = re.compile(r"[><!~]|==\d+\.*\*")

# Docker SHA-256 digest
_DOCKER_DIGEST_RE = re.compile(r"[^@\s]+@sha256:[a-fA-F0-9]{64}")


def classify_npm_selector(selector: str) -> tuple[PinResult, str]:
    """Classify an npm/npx package selector string."""
    if not selector:
        return PinResult.REVIEW, "empty selector"

    # Scoped (@scope/pkg) or bare package — split off the version after the last @
    # A leading @ means it is a scoped package; find version at the LAST @
    if selector.startswith("@"):
        # @scope/pkg or @scope/pkg@version
        at_idx = selector.find("@", 1)
        if at_idx == -1:
            return PinResult.HIGH, "bare scoped package — no version pinned"
        pkg_name = selector[:at_idx]
        version = selector[at_idx + 1 :]
    else:
        parts = selector.split("@", 1)
        pkg_name = parts[0]  # noqa: F841
        version = parts[1] if len(parts) == 2 else ""

    if not version:
        return PinResult.HIGH, "no version specified — resolves to latest at install time"
    if _NPM_TAG_RE.match(version):
        return PinResult.HIGH, f"distribution tag '{version}' can move to any version"
    if _NPM_EXACT_RE.match(version):
        return PinResult.SAFE, "exact version pin"
    if _NPM_RANGE_RE.match(version):
        return PinResult.MEDIUM, f"version range '{version}' permits more than one release"
    # Unknown syntax
    return PinResult.REVIEW, f"unrecognised version syntax '{version}'"


def classify_python_selector(selector: str) -> tuple[PinResult, str]:
    """Classify a Python package selector (pip/uvx/pipx style)."""
    if not selector:
        return PinResult.REVIEW, "empty selector"

    # Strip optional extras [extra1,extra2]
    bare = re.sub(r"\[.*?\]", "", selector).strip()

    if _PY_EXACT_RE.match(bare):
        return PinResult.SAFE, "exact version pin (==)"
    if _PY_RANGE_RE.search(bare):
        return PinResult.MEDIUM, f"version range '{selector}' permits more than one release"
    # Bare package name or VCS / file URL
    if re.match(r"^[A-Za-z0-9._-]+$", bare):
        return PinResult.HIGH, "no version specified — resolves to latest at install time"
    return PinResult.REVIEW, f"unrecognised or non-pinnable selector '{selector}'"


def classify_docker_image(image: str) -> tuple[PinResult, str]:
    """Classify a Docker image reference."""
    if not image:
        return PinResult.REVIEW, "empty image reference"
    if _DOCKER_DIGEST_RE.fullmatch(image):
        return PinResult.SAFE, "image pinned by SHA-256 digest"
    return PinResult.HIGH, "image tag (or no tag) can move to different image content"


# ---------------------------------------------------------------------------
# Command line parsing
# ---------------------------------------------------------------------------

# Package runners we inspect
_NPM_RUNNERS = frozenset({"npx", "npm", "bunx", "bun", "pnpm", "yarn"})
_PY_RUNNERS = frozenset({"uvx", "uv", "pipx"})
_DOCKER_RUNNERS = frozenset({"docker"})


def _strip_flags(args: list[str]) -> list[str]:
    """Remove option flags (starting with -) from an args list."""
    return [a for a in args if not a.startswith("-")]


def classify_command(command: str, args: list[str]) -> tuple[str, PinResult, str] | None:
    """
    Inspect a stdio command+args tuple and return (selector, result, reason),
    or None if the runner is not a recognised package runner.
    """
    if (
        not isinstance(command, str)
        or not command
        or not all(isinstance(arg, str) for arg in args)
    ):
        return None

    cmd = Path(command).name.lower()
    # Strip leading flags from args to find the first positional
    positional = _strip_flags(args)

    # --- npm/npx runners ---
    if cmd in ("npx",):
        # npx [-y] [--package pkg] executable  OR  npx [-y] pkg@version
        # Look for --package / -p flag
        for i, arg in enumerate(args):
            if arg in ("--package", "-p") and i + 1 < len(args):
                selector = args[i + 1]
                result, reason = classify_npm_selector(selector)
                return selector, result, reason
        # Otherwise first positional is the package/executable
        if positional:
            selector = positional[0]
            result, reason = classify_npm_selector(selector)
            return selector, result, reason
        return None

    if cmd in ("npm",):
        # npm exec [-y] pkg@version
        if positional and positional[0] in ("exec", "x"):
            remaining = positional[1:]
            if remaining:
                selector = remaining[0]
                result, reason = classify_npm_selector(selector)
                return selector, result, reason
        return None

    if cmd in ("bunx", "bun"):
        # bunx pkg@version  OR  bun x pkg@version
        effective = (
            positional[1:] if cmd == "bun" and positional and positional[0] == "x" else positional
        )
        if effective:
            selector = effective[0]
            result, reason = classify_npm_selector(selector)
            return selector, result, reason
        return None

    if cmd in ("pnpm",):
        # pnpm dlx pkg@version
        if positional and positional[0] in ("dlx", "exec"):
            remaining = positional[1:]
            if remaining:
                selector = remaining[0]
                result, reason = classify_npm_selector(selector)
                return selector, result, reason
        return None

    if cmd in ("yarn",):
        # yarn dlx pkg@version
        if positional and positional[0] == "dlx":
            remaining = positional[1:]
            if remaining:
                selector = remaining[0]
                result, reason = classify_npm_selector(selector)
                return selector, result, reason
        return None

    # --- Python runners ---
    if cmd in ("uvx",):
        # uvx [--from pkg==version] tool  OR  uvx pkg@version
        for i, arg in enumerate(args):
            if arg in ("--from", "-f") and i + 1 < len(args):
                selector = args[i + 1]
                result, reason = classify_python_selector(selector)
                return selector, result, reason
            if arg.startswith("--from="):
                selector = arg[len("--from=") :]
                result, reason = classify_python_selector(selector)
                return selector, result, reason
        # No --from: first positional is the tool/package (may carry @version)
        if positional:
            raw = positional[0]
            # uvx uses npm-style @version for packages too
            result, reason = classify_npm_selector(raw)
            return raw, result, reason
        return None

    if cmd in ("uv",):
        # uv tool run [--from pkg==version] ...
        if (
            positional
            and positional[0] in ("tool",)
            and len(positional) > 1
            and positional[1] == "run"
        ):
            rest = positional[2:]
            for i, arg in enumerate(args):
                if arg in ("--from", "-f") and i + 1 < len(args):
                    selector = args[i + 1]
                    result, reason = classify_python_selector(selector)
                    return selector, result, reason
                if arg.startswith("--from="):
                    selector = arg[len("--from=") :]
                    result, reason = classify_python_selector(selector)
                    return selector, result, reason
            if rest:
                selector = rest[0]
                result, reason = classify_npm_selector(selector)
                return selector, result, reason
        return None

    if cmd in ("pipx",):
        # pipx run [--spec pkg==version] tool  OR  pipx run pkg@version
        if positional and positional[0] == "run":
            for i, arg in enumerate(args):
                if arg in ("--spec",) and i + 1 < len(args):
                    selector = args[i + 1]
                    result, reason = classify_python_selector(selector)
                    return selector, result, reason
                if arg.startswith("--spec="):
                    selector = arg[len("--spec=") :]
                    result, reason = classify_python_selector(selector)
                    return selector, result, reason
            rest = positional[1:]
            if rest:
                selector = rest[0]
                result, reason = classify_npm_selector(selector)
                return selector, result, reason
        return None

    # --- Docker ---
    if cmd in ("docker",):
        # docker run [opts] image [cmd]
        if not positional or positional[0] not in ("run", "container"):
            return None
        # Skip "run" or "container run"
        offset = (
            1
            if positional[0] == "run"
            else (2 if len(positional) > 1 and positional[1] == "run" else None)
        )
        if offset is None:
            return None
        docker_positional = positional[offset:]
        if docker_positional:
            image = docker_positional[0]
            result, reason = classify_docker_image(image)
            return image, result, reason
        return None

    return None


# ---------------------------------------------------------------------------
# Config parsing
# ---------------------------------------------------------------------------


def _findings_from_server(
    config_path: str,
    server_name: str,
    command: str | None,
    args: list[str],
    allowlist: frozenset[str],
) -> list[Finding]:
    """Produce findings for one MCP server entry."""
    if server_name in allowlist:
        return []
    if not command:
        return []
    parsed = classify_command(command, args)
    if parsed is None:
        return []
    selector, result, reason = parsed
    if result == PinResult.SAFE:
        return []
    runner = Path(command).name
    return [
        Finding(
            config_path=config_path,
            server_name=server_name,
            selector=selector,
            result=result,
            reason=reason,
            runner=runner,
        )
    ]


def _parse_mcp_json(
    path: Path,
    allowlist: frozenset[str],
) -> list[Finding]:
    """Parse a .mcp.json / Claude Desktop-style JSON file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (json.JSONDecodeError, OSError):
        return []

    if not isinstance(data, dict):
        return []
    servers: dict[str, Any] = data.get("mcpServers", {})
    if not isinstance(servers, dict):
        return []

    findings: list[Finding] = []
    for name, cfg in servers.items():
        if not isinstance(cfg, dict):
            continue
        command = cfg.get("command", "")
        args = cfg.get("args", [])
        if not isinstance(args, list):
            args = []
        findings.extend(_findings_from_server(str(path), name, command, args, allowlist))
    return findings


def _parse_mcp_yaml(
    path: Path,
    allowlist: frozenset[str],
) -> list[Finding]:
    """
    Parse a standalone MCP YAML file (``tools/mcp/<name>.yaml``).

    These declare one server per file at the top level.
    """
    if yaml is None:  # pragma: no cover
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, yaml.YAMLError):
        return []
    if not isinstance(data, dict):
        return []

    transport = data.get("transport", "http")
    if transport != "stdio":
        return []

    name = data.get("name", path.stem)
    command = data.get("command", "")
    args = data.get("args", [])
    if not isinstance(args, list):
        args = []
    return _findings_from_server(str(path), name, command, args, allowlist)


def _parse_agent_yaml(
    path: Path,
    allowlist: frozenset[str],
) -> list[Finding]:
    """
    Parse an Omnigent agent YAML config (``spec_version: 1``).

    Looks at the top-level ``tools:`` mapping for entries with ``type: mcp``
    plus an inline ``command:`` / ``args:``.  Also recurses into ``tools/mcp/``
    directories adjacent to the config file.
    """
    if yaml is None:  # pragma: no cover
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, yaml.YAMLError):
        return []
    if not isinstance(data, dict):
        return []
    # Only agent YAML files
    if data.get("spec_version") not in (1, "1"):
        return []

    findings: list[Finding] = []
    tools = data.get("tools", {})
    if isinstance(tools, dict):
        for tool_name, tool_cfg in tools.items():
            if not isinstance(tool_cfg, dict):
                continue
            if tool_cfg.get("type") != "mcp":
                continue
            command = tool_cfg.get("command", "")
            args = tool_cfg.get("args", [])
            if not isinstance(args, list):
                args = []
            findings.extend(_findings_from_server(str(path), tool_name, command, args, allowlist))

    return findings


# Well-known JSON MCP config file names (Claude, Cursor, VS Code, Windsurf, etc.)
_JSON_MCP_FILENAMES = frozenset(
    {
        ".mcp.json",
        "mcp.json",
    }
)

_JSON_MCP_DIRS = (
    ".cursor",
    ".vscode",
    ".windsurf",
    ".kiro/settings",
    ".github",
)


@dataclass
class CheckResult:
    """Aggregated result of a scan."""

    findings: list[Finding] = field(default_factory=list)
    scanned: list[str] = field(default_factory=list)

    @property
    def has_findings(self) -> bool:
        return bool(self.findings)

    def as_dict(self) -> dict[str, Any]:
        return {
            "findings": [f.as_dict() for f in self.findings],
            "scanned": self.scanned,
            "total": len(self.findings),
        }


def check_path(
    root: Path,
    *,
    allowlist: frozenset[str] = frozenset(),
    include_home_configs: bool = False,
) -> CheckResult:
    """
    Scan *root* (file or directory) for unpinned MCP package runners.

    :param root: A file to check directly, or a directory to scan recursively.
    :param allowlist: Server names whose findings are suppressed.
    :param include_home_configs: When True, also scan ``~/.omnigent/agent-configs/``.
    """
    result = CheckResult()

    def _scan_file(p: Path) -> None:
        result.scanned.append(str(p))
        name = p.name.lower()
        suffix = p.suffix.lower()

        if name in _JSON_MCP_FILENAMES or (suffix == ".json" and name != "package.json"):
            result.findings.extend(_parse_mcp_json(p, allowlist))
        elif suffix in (".yaml", ".yml"):
            # Could be agent YAML or standalone MCP YAML
            result.findings.extend(_parse_agent_yaml(p, allowlist))
            result.findings.extend(_parse_mcp_yaml(p, allowlist))

    def _scan_dir(d: Path) -> None:
        if not d.is_dir():
            return
        # Top-level well-known JSON configs
        for fname in _JSON_MCP_FILENAMES:
            candidate = d / fname
            if candidate.is_file():
                _scan_file(candidate)
        # Sub-directory JSON configs (cursor, vscode, etc.)
        for subdir in _JSON_MCP_DIRS:
            candidate = d / subdir / "mcp.json"
            if candidate.is_file():
                _scan_file(candidate)

        # Agent YAML: agent-configs/, examples/, tools/mcp/
        for pattern in ("agent-configs/**/*.yaml", "examples/**/*.yaml", "tools/mcp/**/*.yaml"):
            for p in sorted(d.glob(pattern)):
                _scan_file(p)

        # Standalone config.yaml and config.yml at root
        for fname in ("config.yaml", "config.yml"):
            candidate = d / fname
            if candidate.is_file():
                _scan_file(candidate)

    if root.is_file():
        _scan_file(root)
    else:
        _scan_dir(root)

    if include_home_configs:
        home_configs = Path.home() / ".omnigent" / "agent-configs"
        if home_configs.is_dir():
            for p in sorted(home_configs.glob("**/*.yaml")):
                _scan_file(p)

    # Deduplicate scanned list
    seen: set[str] = set()
    deduped: list[str] = []
    for s in result.scanned:
        if s not in seen:
            seen.add(s)
            deduped.append(s)
    result.scanned = deduped

    return result


def load_allowlist(allowlist_path: Path) -> frozenset[str]:
    """
    Load a plain-text allowlist file: one server name per line, ``#`` comments stripped.

    Server names on the allowlist are silently skipped during scanning.
    """
    lines = allowlist_path.read_text(encoding="utf-8", errors="replace").splitlines()
    names: set[str] = set()
    for line in lines:
        stripped = line.split("#", 1)[0].strip()
        if stripped:
            names.add(stripped)
    return frozenset(names)
