"""Approval policy: classify a harness tool call into a risk class (ADR-0012).

Pure module. Inputs are only the tool name, the structured tool arguments, the
session's workspace roots, and the loaded policy. Model text, tool
descriptions, and reasons are never inputs, so a hostile prompt cannot change
the decision for the same structured call.

Risk classes, lowest to highest: ``R0`` read, ``R1`` workspace write, ``R2``
risky, ``R3`` destructive or production. A compound shell command takes the
class of its riskiest part; an unparseable one is at least ``R2``.
"""

from __future__ import annotations

import codecs
import fnmatch
import hashlib
import logging
import os
import re
import shlex
from bisect import bisect_left
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from omnigent.policies.builtins._lint_config import (
    is_lint_config_path,
    pyproject_edit_touches_lint_section,
)
from omnigent.policies.builtins._shell import (
    MAX_SHELL_NESTING,
    SHELL_INTERPRETERS,
    UnsupportedShellSyntax,
    is_shell_interpreter,
    is_unresolved_invocation,
    real_invocation_tokens,
    split_command_segments,
    unwrap_shell_command,
    wrapper_arguments,
)

_logger = logging.getLogger(__name__)

DEFAULT_POLICY_RESOURCE = "approval_default.yaml"
PROJECT_POLICY_RELATIVE_PATH = Path(".omnigent") / "approval-policy.yaml"
PROJECT_POLICY_DIRNAME = "approval-policies"
OUTCOMES = ("allow", "escalate", "deny")
MIN_ESCALATION_TIMEOUT_SECONDS = 30
MAX_ESCALATION_TIMEOUT_SECONDS = 86_400
_PATH_ARGUMENT_KEYS = ("file_path", "path", "notebook_path")
# Redirect word: optional fd (``2``, ``&`` for ``&>``, ``{name}``), operator, optional
# ``&`` (``>&``/``<&``), then the target glued on or in the next word.
_REDIRECT_RE = re.compile(r"^(?:\d+|&|\{[A-Za-z_]\w*\})?(>>|>\||<>|<<<|<<|>|<)(&?)(.*)$")
# ``>&2``, ``<&0``, ``>&-``, ``>&3-``: descriptor duplication or close, not a file.
_FD_TARGET_RE = re.compile(r"^(?:\d+-?|-)$")
_NULL_DEVICES = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr"})
# Characters after ``$`` that start a parameter, arithmetic or command expansion.
_EXPANSION_FOLLOWERS = frozenset("_{(@*#?$!-")
_GLOB_CHARS = frozenset("*?[")
# A longer command always needs approval, whatever else its classification says.
MAX_COMMAND_CHARS = 16_384

# Destructive commands spotted in raw text, for segments whose words cannot be
# trusted (expansions, substitutions, unparseable syntax).
_COMMAND_RUN_RE = re.compile(r"[^;&|\n]+")
# A command, what makes it destructive, and a later word that makes it harmless.
_DESTRUCTIVE_TEXT_PATTERNS = (
    (
        re.compile(r"(?<![\w.-])git\b"),
        re.compile(r"\bpush\b"),
        re.compile(r"\bstash\b"),
    ),
    (re.compile(r"(?<![\w.-])gh\b"), re.compile(r"\bpr\s+merge\b"), None),
    (
        re.compile(r"(?<![\w.-])rm\b"),
        re.compile(r"\s-(?:-recursive|-force|[A-Za-z]*[rRf])"),
        None,
    ),
)


class RiskClass(str, Enum):
    """Risk class of one tool call. Compare with :func:`riskier`."""

    R0 = "R0"
    R1 = "R1"
    R2 = "R2"
    R3 = "R3"

    @property
    def rank(self) -> int:
        """Ordering key: ``R0`` is 0, ``R3`` is 3."""
        return int(self.value[1])


class ApprovalPolicyError(ValueError):
    """A policy file is malformed. The message is safe to log."""


@dataclass(frozen=True)
class Classification:
    """Built-in classification of one call.

    :param risk_class: The call's risk class.
    :param rule_id: Stable id of the built-in rule that decided, e.g.
        ``"r0.read_tool"`` or ``"r3.force_push"``.
    """

    risk_class: RiskClass
    rule_id: str


@dataclass(frozen=True)
class ApprovalRule:
    """One configured rule, checked before the class table.

    :param rule_id: Stable id, recorded in audit rows.
    :param tools: Tool-name globs. Empty matches every tool.
    :param command: Regex searched in a shell ``command`` argument, or ``None``.
    :param path: Glob matched against the resolved path argument, or ``None``.
    :param action: ``allow`` / ``escalate`` / ``deny``.
    :param source: ``global`` or ``project``. Project rules cannot loosen R3.
    """

    rule_id: str
    tools: tuple[str, ...]
    command: re.Pattern[str] | None
    path: str | None
    action: str
    source: str


@dataclass(frozen=True)
class ApprovalDecision:
    """The policy outcome for one call.

    :param risk_class: Built-in risk class.
    :param rule_id: Configured rule id when one matched, else the built-in id.
    :param outcome: ``allow`` / ``escalate`` / ``deny``.
    :param policy_hash: SHA-256 of the policy file bytes in effect.
    """

    risk_class: RiskClass
    rule_id: str
    outcome: str
    policy_hash: str


@dataclass(frozen=True)
class ApprovalPolicy:
    """A loaded policy: the global default plus an optional project override."""

    enabled: bool
    escalation_timeout_seconds: int
    classes: Mapping[RiskClass, str]
    passthrough_tools: frozenset[str]
    read_tools: frozenset[str]
    write_tools: frozenset[str]
    network_tools: frozenset[str]
    shell_tools: frozenset[str]
    external_send_tools: tuple[str, ...]
    read_commands: frozenset[str]
    git_read_subcommands: frozenset[str]
    git_local_write_subcommands: frozenset[str]
    gh_read_subcommands: tuple[tuple[str, ...], ...]
    gh_risky_subcommands: tuple[tuple[str, ...], ...]
    test_commands: tuple[tuple[str, ...], ...]
    workspace_write_commands: frozenset[str]
    network_commands: frozenset[str]
    install_commands: tuple[tuple[str, ...], ...]
    privileged_commands: frozenset[str]
    external_send_commands: frozenset[str]
    deploy_patterns: tuple[re.Pattern[str], ...]
    external_send_patterns: tuple[re.Pattern[str], ...]
    protected_branches: frozenset[str]
    protected_ports: tuple[int, ...]
    secret_path_patterns: tuple[str, ...]
    secret_path_exceptions: frozenset[str]
    protected_write_patterns: tuple[str, ...]
    rules: tuple[ApprovalRule, ...] = ()
    policy_hash: str = ""
    sources: tuple[str, ...] = field(default_factory=tuple)

    def is_passthrough(self, tool_name: str) -> bool:
        """Whether the gate leaves this tool's card to the human."""
        return tool_name in self.passthrough_tools


# ── Loading ──────────────────────────────────────────────────────────


def _str_list(raw: Mapping[str, Any], key: str) -> list[str]:
    value = raw.get(key, [])
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ApprovalPolicyError(f"{key} must be a list of strings")
    return list(value)


def _section(raw: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = raw.get(key, {})
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ApprovalPolicyError(f"{key} must be a mapping")
    return value


def _word_phrases(values: Iterable[str]) -> tuple[tuple[str, ...], ...]:
    return tuple(tuple(value.split()) for value in values if value.strip())


def _compile_patterns(values: Iterable[str], key: str) -> tuple[re.Pattern[str], ...]:
    compiled: list[re.Pattern[str]] = []
    for value in values:
        try:
            compiled.append(re.compile(value))
        except re.error as exc:
            raise ApprovalPolicyError(f"{key} has an invalid regex: {exc}") from exc
    return tuple(compiled)


def _timeout(raw: object) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ApprovalPolicyError("settings.escalation_timeout_seconds must be an integer")
    return max(MIN_ESCALATION_TIMEOUT_SECONDS, min(MAX_ESCALATION_TIMEOUT_SECONDS, raw))


def _classes(raw: Mapping[str, Any]) -> dict[RiskClass, str]:
    parsed: dict[RiskClass, str] = {}
    for key, value in raw.items():
        try:
            risk_class = RiskClass(str(key))
        except ValueError as exc:
            raise ApprovalPolicyError(f"classes has an unknown class {key!r}") from exc
        if value not in OUTCOMES:
            raise ApprovalPolicyError(f"classes.{key} must be one of {', '.join(OUTCOMES)}")
        parsed[risk_class] = str(value)
    return parsed


def _rules(raw: object, source: str) -> tuple[ApprovalRule, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ApprovalPolicyError("rules must be a list")
    rules: list[ApprovalRule] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise ApprovalPolicyError(f"rules[{index}] must be a mapping")
        rule_id = entry.get("id")
        if not isinstance(rule_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", rule_id):
            raise ApprovalPolicyError(f"rules[{index}].id must be a short identifier")
        if rule_id in seen:
            raise ApprovalPolicyError(f"rules has a duplicate id {rule_id!r}")
        seen.add(rule_id)
        action = entry.get("action")
        if action not in OUTCOMES:
            raise ApprovalPolicyError(
                f"rules[{index}].action must be one of {', '.join(OUTCOMES)}"
            )
        tools_raw = entry.get("tool", [])
        tools = [tools_raw] if isinstance(tools_raw, str) else tools_raw
        if not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools):
            raise ApprovalPolicyError(f"rules[{index}].tool must be a string or list")
        match = entry.get("match") or {}
        if not isinstance(match, Mapping):
            raise ApprovalPolicyError(f"rules[{index}].match must be a mapping")
        command_raw = match.get("command")
        path_raw = match.get("path")
        if command_raw is not None and not isinstance(command_raw, str):
            raise ApprovalPolicyError(f"rules[{index}].match.command must be a string")
        if path_raw is not None and not isinstance(path_raw, str):
            raise ApprovalPolicyError(f"rules[{index}].match.path must be a string")
        command = (
            _compile_patterns([command_raw], f"rules[{index}].match.command")[0]
            if (command_raw is not None)
            else None
        )
        rules.append(
            ApprovalRule(
                rule_id=f"{source}:{rule_id}",
                tools=tuple(tools),
                command=command,
                path=path_raw,
                action=str(action),
                source=source,
            )
        )
    return tuple(rules)


def _parse_yaml(text: str, origin: str) -> Mapping[str, Any]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ApprovalPolicyError(f"{origin} is not valid YAML") from exc
    if data is None:
        return {}
    if not isinstance(data, Mapping):
        raise ApprovalPolicyError(f"{origin} must be a mapping")
    return data


def parse_policy(text: str, *, origin: str = "approval policy") -> ApprovalPolicy:
    """Parse a complete (global) policy document.

    :param text: YAML text with every section of ``approval_default.yaml``.
    :param origin: Label used in error messages.
    :returns: The parsed policy. Its hash covers *text* only.
    :raises ApprovalPolicyError: When a section is malformed or a class is missing.
    """
    raw = _parse_yaml(text, origin)
    settings = _section(raw, "settings")
    tools = _section(raw, "tools")
    shell = _section(raw, "shell")
    classes = _classes(_section(raw, "classes"))
    missing = [risk.value for risk in RiskClass if risk not in classes]
    if missing:
        raise ApprovalPolicyError(f"classes is missing {', '.join(missing)}")
    enabled = settings.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ApprovalPolicyError("settings.enabled must be a boolean")
    ports = raw.get("protected_ports", [])
    if not isinstance(ports, list) or not all(
        isinstance(port, int) and not isinstance(port, bool) for port in ports
    ):
        raise ApprovalPolicyError("protected_ports must be a list of integers")
    return ApprovalPolicy(
        enabled=enabled,
        escalation_timeout_seconds=_timeout(settings.get("escalation_timeout_seconds", 900)),
        classes=classes,
        passthrough_tools=frozenset(_str_list(raw, "passthrough_tools")),
        read_tools=frozenset(_str_list(tools, "read")),
        write_tools=frozenset(_str_list(tools, "write")),
        network_tools=frozenset(_str_list(tools, "network")),
        shell_tools=frozenset(_str_list(tools, "shell")),
        external_send_tools=tuple(_str_list(tools, "external_send")),
        read_commands=frozenset(_str_list(shell, "read_commands")),
        git_read_subcommands=frozenset(_str_list(shell, "git_read_subcommands")),
        git_local_write_subcommands=frozenset(_str_list(shell, "git_local_write_subcommands")),
        gh_read_subcommands=_word_phrases(_str_list(shell, "gh_read_subcommands")),
        gh_risky_subcommands=_word_phrases(_str_list(shell, "gh_risky_subcommands")),
        test_commands=_word_phrases(_str_list(shell, "test_commands")),
        workspace_write_commands=frozenset(_str_list(shell, "workspace_write_commands")),
        network_commands=frozenset(_str_list(shell, "network_commands")),
        install_commands=_word_phrases(_str_list(shell, "install_commands")),
        privileged_commands=frozenset(_str_list(shell, "privileged_commands")),
        external_send_commands=frozenset(_str_list(shell, "external_send_commands")),
        deploy_patterns=_compile_patterns(_str_list(shell, "deploy_patterns"), "deploy_patterns"),
        external_send_patterns=_compile_patterns(
            _str_list(shell, "external_send_patterns"), "external_send_patterns"
        ),
        protected_branches=frozenset(_str_list(raw, "protected_branches")),
        protected_ports=tuple(ports),
        secret_path_patterns=tuple(_str_list(raw, "secret_path_patterns")),
        secret_path_exceptions=frozenset(_str_list(raw, "secret_path_exceptions")),
        protected_write_patterns=tuple(_str_list(raw, "protected_write_patterns")),
        rules=_rules(raw.get("rules"), "global"),
        policy_hash=_digest(text),
        sources=(origin,),
    )


def _digest(*parts: str) -> str:
    hasher = hashlib.sha256()
    for part in parts:
        hasher.update(part.encode("utf-8"))
        hasher.update(b"\0")
    return hasher.hexdigest()


def default_policy_text() -> str:
    """Return the packaged ``approval_default.yaml`` text."""
    return (
        resources.files("omnigent.policies")
        .joinpath(DEFAULT_POLICY_RESOURCE)
        .read_text(encoding="utf-8")
    )


def load_global_policy(path: str | os.PathLike[str] | None = None) -> ApprovalPolicy:
    """Load the global policy from *path*, or the packaged default.

    :param path: Server-configured replacement for the packaged file. A
        replacement may change any class, including R3.
    :raises ApprovalPolicyError: When the file is unreadable or malformed.
    """
    if path is None:
        return parse_policy(default_policy_text(), origin="package:approval_default.yaml")
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ApprovalPolicyError("global approval policy file is unreadable") from exc
    return parse_policy(text, origin=f"file:{path}")


_OVERRIDE_KEYS = frozenset({"version", "settings", "classes", "rules"})


def apply_project_override(
    base: ApprovalPolicy, text: str, *, origin: str = "project override"
) -> ApprovalPolicy:
    """Merge a project override into *base*.

    Only ``classes``, ``rules``, and ``settings.escalation_timeout_seconds``
    may be set. ``classes.R3`` must stay ``deny``; project rules are clamped so
    they cannot loosen an R3 call (see :func:`decide`).

    :raises ApprovalPolicyError: When the override is malformed or tries to
        loosen R3 or change another section.
    """
    raw = _parse_yaml(text, origin)
    unknown = sorted(set(raw) - _OVERRIDE_KEYS)
    if unknown:
        raise ApprovalPolicyError(f"{origin} may not set {', '.join(unknown)}")
    classes = dict(base.classes)
    override_classes = _classes(_section(raw, "classes"))
    if override_classes.get(RiskClass.R3, "deny") != "deny":
        raise ApprovalPolicyError(f"{origin} may not change classes.R3")
    classes.update(override_classes)
    settings = _section(raw, "settings")
    unknown_settings = sorted(set(settings) - {"escalation_timeout_seconds"})
    if unknown_settings:
        raise ApprovalPolicyError(f"{origin} may not set settings.{unknown_settings[0]}")
    timeout = base.escalation_timeout_seconds
    if "escalation_timeout_seconds" in settings:
        timeout = _timeout(settings["escalation_timeout_seconds"])
    project_rules = _rules(raw.get("rules"), "project")
    return replace(
        base,
        classes=classes,
        escalation_timeout_seconds=timeout,
        rules=project_rules + base.rules,
        policy_hash=_digest(base.policy_hash, text),
        sources=(*base.sources, origin),
    )


def project_override_candidates(
    project_id: str | None,
    project_workspace: str | None,
    data_dir: str | os.PathLike[str] | None,
) -> list[Path]:
    """Return override file paths in precedence order (first existing wins)."""
    candidates: list[Path] = []
    if project_workspace:
        candidates.append(Path(project_workspace) / PROJECT_POLICY_RELATIVE_PATH)
    if project_id and data_dir is not None and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", project_id):
        candidates.append(Path(data_dir) / PROJECT_POLICY_DIRNAME / f"{project_id}.yaml")
    return candidates


def load_effective_policy(
    base: ApprovalPolicy,
    *,
    project_id: str | None,
    project_workspace: str | None,
    data_dir: str | os.PathLike[str] | None,
) -> ApprovalPolicy:
    """Return *base* merged with the project's override file, if one exists.

    An unreadable or invalid override logs an error and returns *base*.
    """
    for candidate in project_override_candidates(project_id, project_workspace, data_dir):
        if not candidate.is_file():
            continue
        try:
            text = candidate.read_text(encoding="utf-8")
            return apply_project_override(base, text, origin=f"file:{candidate}")
        except (OSError, ApprovalPolicyError) as exc:
            _logger.error(
                "approval policy override %s rejected (%s); using the global default",
                candidate,
                exc,
            )
            return base
    return base


# ── Classification ───────────────────────────────────────────────────


def riskier(first: Classification, second: Classification) -> Classification:
    """Return the riskier classification; ties keep *first*."""
    return second if second.risk_class.rank > first.risk_class.rank else first


def _expand_home(path: str) -> str:
    return os.path.expanduser(path) if path.startswith("~") else path


def resolve_path(path: str, roots: Sequence[str]) -> str:
    """Resolve *path* (``~``, ``..``, symlinks) against the first root."""
    expanded = _expand_home(path)
    if not os.path.isabs(expanded):
        base = roots[0] if roots else os.getcwd()
        expanded = os.path.join(base, expanded)
    return os.path.realpath(expanded)


def normalize_roots(roots: Iterable[str]) -> list[str]:
    """Resolve and de-duplicate workspace roots, keeping their order."""
    seen: list[str] = []
    for root in roots:
        if not root:
            continue
        resolved = os.path.realpath(_expand_home(root))
        if resolved != os.sep and resolved not in seen:
            seen.append(resolved)
    return seen


def path_inside_roots(resolved: str, roots: Sequence[str]) -> bool:
    """Whether the resolved path is one of *roots* or below one."""
    for root in roots:
        if resolved == root or resolved.startswith(root.rstrip(os.sep) + os.sep):
            return True
    return False


def _is_secret(policy: ApprovalPolicy, resolved: str) -> bool:
    # Case is ignored: ``ID_RSA`` opens ``id_rsa`` on a case-insensitive volume.
    name = os.path.basename(resolved).casefold()
    if name in policy.secret_path_exceptions:
        return False
    return any(
        fnmatch.fnmatchcase(name, pattern.casefold()) for pattern in policy.secret_path_patterns
    )


def _glob_match(resolved: str, pattern: str) -> bool:
    expanded = _expand_home(pattern)
    if fnmatch.fnmatchcase(resolved, expanded):
        return True
    # ``**/x`` also matches ``x`` at any depth, including a root-level file.
    if expanded.startswith("**/"):
        return fnmatch.fnmatchcase(resolved, "*/" + expanded[3:])
    return False


_MACOS_DATA_VOLUME = "/System/Volumes/Data/"
# Root-level firmlink targets (see /usr/share/firmlinks): /etc, /var, and
# /tmp really live at /private/{etc,var,tmp} on the data volume.
_MACOS_FIRMLINK_ROOTS = ("etc", "var", "tmp")


def _firmlink_root_views(path: str) -> list[str]:
    """Both spellings of a firmlinked root path: ``/private/etc/x`` and ``/etc/x``.

    macOS firmlinks ``/etc``, ``/var``, and ``/tmp`` to ``/private/{...}`` on
    the data volume; a protected glob may name either spelling, so both are
    matched. The original is kept, never replaced.
    """
    views = [path]
    for root in _MACOS_FIRMLINK_ROOTS:
        private = f"/private/{root}"
        plain = f"/{root}"
        if path == private or path.startswith(private + "/"):
            views.append(plain + path[len(private) :])
        elif path == plain or path.startswith(plain + "/"):
            views.append(private + path[len(plain) :])
    return views


def _path_views(path: str) -> list[str]:
    """Every alias a protected glob must be checked against for *path*.

    A data-volume path (``/System/Volumes/Data/X``) is the same file as
    ``/X``; that linked view is added, and firmlink root spellings are added
    for both the original and the linked view. ``/System/Volumes/Data/private/
    etc/hosts`` therefore matches ``/etc/**`` and stays R3.
    """
    views = _firmlink_root_views(path)
    if path.startswith(_MACOS_DATA_VOLUME):
        linked = "/" + path[len(_MACOS_DATA_VOLUME) :]
        views.extend(_firmlink_root_views(linked))
    return views


def _protected_glob_match(view: str, pattern: str) -> bool:
    """Case-insensitive match; ``dir/**`` also covers ``dir`` itself.

    Replacing, removing or copying into the directory changes what it holds.
    """
    folded = view.casefold()
    pattern = _expand_home(pattern).casefold()
    if _glob_match(folded, pattern) or (
        pattern.endswith("/**") and _glob_match(folded + "/", pattern)
    ):
        return True
    # ``.omnigent`` holds the policy file: replacing the directory replaces the file.
    directory = pattern.rpartition("/")[0]
    return directory.endswith("/.omnigent") and _glob_match(folded, directory)


def _is_protected_write(policy: ApprovalPolicy, *paths: str) -> bool:
    """Whether any view of any path matches a protected-write glob.

    A data-volume path keeps its original resolved form in the match set and
    gains its linked-path views (never a replacement), so a firmlink alias of
    a protected system location stays R3. The one exception is ``/System/**``
    for paths under ``/System/Volumes/Data/``: macOS links user data (e.g.
    ``/home``) there, so that glob is judged on the mapped views only —
    otherwise every data-volume write would be R3 again. Every other glob
    is checked against all views.
    """
    for path in paths:
        under_data = path.startswith(_MACOS_DATA_VOLUME)
        views = _path_views(path)
        for pattern in policy.protected_write_patterns:
            if under_data and _expand_home(pattern) in {"/System/*", "/System/**"}:
                # Judged on the linked views only: the original /System/...
                # spelling of user data (e.g. /home) is not a system write.
                candidates = [view for view in views if not view.startswith(_MACOS_DATA_VOLUME)]
            else:
                candidates = views
            if any(_protected_glob_match(view, pattern) for view in candidates):
                return True
    return False


def _literal_path(path: str, roots: Sequence[str]) -> str:
    """Absolute, ``..``-collapsed path without following symlinks."""
    expanded = _expand_home(path)
    if not os.path.isabs(expanded):
        expanded = os.path.join(roots[0] if roots else os.getcwd(), expanded)
    return os.path.normpath(expanded)


def _classify_path(
    policy: ApprovalPolicy,
    raw_path: str,
    roots: Sequence[str],
    *,
    write: bool,
) -> Classification:
    resolved = resolve_path(raw_path, roots)
    if resolved in _NULL_DEVICES:
        return Classification(RiskClass.R0, "r0.null_device")
    if _is_secret(policy, resolved):
        return Classification(RiskClass.R3, "r3.secret_file")
    if write and _is_protected_write(policy, resolved, _literal_path(raw_path, roots)):
        return Classification(RiskClass.R3, "r3.protected_path")
    if not path_inside_roots(resolved, roots):
        return Classification(RiskClass.R2, "r2.path_outside_roots")
    if write:
        if is_lint_config_path(raw_path) or is_lint_config_path(resolved):
            return Classification(RiskClass.R2, "r2.lint_config_write")
        return Classification(RiskClass.R1, "r1.workspace_write")
    return Classification(RiskClass.R0, "r0.workspace_read")


def _path_arguments(tool_input: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in _PATH_ARGUMENT_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            paths.append(value)
    return paths


def _mentions_protected_port(policy: ApprovalPolicy, text: str) -> bool:
    return any(
        re.search(rf"(?<![0-9]){port}(?![0-9])", text) is not None
        for port in policy.protected_ports
    )


def _tool_glob(tool_name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in patterns)


def classify(
    policy: ApprovalPolicy,
    tool_name: str,
    tool_input: Mapping[str, Any] | None,
    roots: Sequence[str],
) -> Classification:
    """Classify one harness tool call.

    :param policy: The effective policy.
    :param tool_name: Harness tool name, e.g. ``"Read"`` or ``"Bash"``.
    :param tool_input: Structured tool arguments. Free-text fields such as a
        ``description`` are ignored.
    :param roots: Resolved workspace roots (see :func:`normalize_roots`).
    :returns: The built-in classification.
    """
    args = tool_input if isinstance(tool_input, Mapping) else {}
    if _tool_glob(tool_name, policy.external_send_tools):
        return Classification(RiskClass.R3, "r3.external_send_tool")
    if tool_name in policy.shell_tools:
        command = args.get("command")
        if isinstance(command, list) and all(isinstance(part, str) for part in command):
            command = shlex.join(command)
        if not isinstance(command, str) or not command.strip():
            return Classification(RiskClass.R2, "r2.shell_unparseable")
        if len(command) > MAX_COMMAND_CHARS:
            too_long = _long_command_floor(policy, command)
            return classify_command(policy, command, roots, floor=too_long)
        return classify_command(policy, command, roots)
    if tool_name in policy.network_tools:
        url = args.get("url")
        if isinstance(url, str) and _mentions_protected_port(policy, url):
            return Classification(RiskClass.R3, "r3.protected_port")
        if isinstance(url, str) and any(p.search(url) for p in policy.external_send_patterns):
            return Classification(RiskClass.R3, "r3.external_send")
        return Classification(RiskClass.R2, "r2.network_tool")
    if tool_name in policy.read_tools or tool_name in policy.write_tools:
        write = tool_name in policy.write_tools
        paths = _path_arguments(args)
        if not paths:
            if write:
                return Classification(RiskClass.R2, "r2.write_without_path")
            return Classification(RiskClass.R0, "r0.read_tool")
        result = Classification(
            RiskClass.R1 if write else RiskClass.R0,
            "r1.write_tool" if write else "r0.read_tool",
        )
        for path in paths:
            result = riskier(result, _classify_path(policy, path, roots, write=write))
        # Lint/formatter config protection: flag writes to protected config files.
        if write:
            for path in paths:
                basename = path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
                if basename.lower() == "pyproject.toml" and pyproject_edit_touches_lint_section(
                    args
                ):
                    result = riskier(result, Classification(RiskClass.R2, "r2.lint_config_write"))
        return result
    return Classification(RiskClass.R2, "r2.unknown_tool")


@dataclass(frozen=True)
class ShellWord:
    """One shell word as :func:`shlex.split` returns it, with expansion flags.

    :param text: The word after quote removal.
    :param expands: Holds an unquoted or double-quoted ``$`` expansion or backtick.
    :param tilde: Starts with an unquoted ``~`` (also right after a redirect).
    :param glob: Holds an unquoted ``*``, ``?`` or ``[``.
    :param brace: Holds an unquoted brace expansion (``{a,b}`` or ``{1..3}``).
    :param joined: Glued to the previous word with no whitespace between.
    :param redirect: An unquoted redirect operator such as ``>``, ``2>&`` or ``<``.
    """

    text: str
    expands: bool = False
    tilde: bool = False
    glob: bool = False
    brace: bool = False
    joined: bool = False
    redirect: bool = False


_NO_FLAGS = {"expands": False, "tilde": False, "glob": False, "brace": False}


def _brace_expansion_starts(text: str) -> frozenset[int]:
    """Positions of each unquoted ``{`` with a ``,`` or ``..`` before its matching ``}``.

    Quoted spans (``{"/etc",x}``) are skipped, not treated as the end of the word;
    nested braces count too. Over-flagging only makes a call stricter.
    """
    starts: set[int] = set()
    open_braces: list[int] = []
    # Open braces that hold a separator; it counts for the enclosing ones as well.
    separated = 0
    quote: str | None = None
    position = 0
    while position < len(text):
        char = text[position]
        if quote is not None:
            if char == quote:
                quote = None
            elif char == "\\" and quote == '"':
                position += 1
        elif char == "\\":
            position += 1
        elif char in "'\"":
            quote = char
        elif char.isspace():
            open_braces.clear()
            separated = 0
        elif char == "{":
            open_braces.append(position)
        elif char == "}":
            if open_braces:
                start = open_braces.pop()
                if separated > len(open_braces):
                    starts.add(start)
                    separated = len(open_braces)
        elif char == "," or text.startswith("..", position):
            separated = len(open_braces)
        position += 1
    return frozenset(starts)


def _starts_expansion(text: str, index: int) -> bool:
    if text[index] == "`":
        return True
    follower = text[index + 1] if index + 1 < len(text) else ""
    if text[index] == "!":
        # History expansion (``!!``, ``!-2``, ``!git``); a lone ``!`` is negation.
        return bool(follower) and (follower.isalnum() or follower in "!-?$#")
    if text[index] != "$" or index + 1 >= len(text):
        return False
    follower = text[index + 1]
    return follower.isalnum() or follower in _EXPANSION_FOLLOWERS


_REDIRECT_OPERATORS = ("<<<", "<<", "<>", ">>", ">|", ">", "<")
_FD_PREFIX_RE = re.compile(r"^(?:\d+|&|\{[A-Za-z_]\w*\})$")


def shell_words(segment: str) -> list[ShellWord]:
    """Split *segment* into shell words, flagging what the shell would expand.

    An unquoted ``<`` or ``>`` always starts its own operator word (``redirect``),
    even inside a word: ``x>/etc/f`` is ``x``, ``>``, ``/etc/f``. A preceding
    word made only of an fd (``2``, ``&``, ``{fd}``) becomes the operator's
    prefix, and a ``&`` after ``>``/``<`` joins it (``2>&``). Words glued to
    the previous one are ``joined``, so :func:`shlex_view` restores shlex words.

    :raises ValueError: On an unterminated quote or a trailing backslash.
    """
    words: list[ShellWord] = []
    buf: list[str] = []
    flags = dict(_NO_FLAGS)
    in_word = quoted = joined = False
    quote: str | None = None
    brace_starts = _brace_expansion_starts(segment)
    index = 0
    while index < len(segment):
        char = segment[index]
        if quote == "'":
            if char == "'":
                quote = None
            else:
                buf.append(char)
        elif quote == '"':
            if char == '"':
                quote = None
            elif char == "\\" and index + 1 < len(segment) and segment[index + 1] in '"\\':
                buf.append(segment[index + 1])
                index += 1
            else:
                flags["expands"] = flags["expands"] or _starts_expansion(segment, index)
                buf.append(char)
        elif char.isspace():
            if in_word:
                words.append(ShellWord("".join(buf), joined=joined, **flags))
            buf, flags, in_word, quoted, joined = [], dict(_NO_FLAGS), False, False, False
        elif char in "<>":
            current = "".join(buf)
            prefix = ""
            if in_word and not quoted and _FD_PREFIX_RE.match(current):
                prefix, operator_joined = current, joined
            else:
                operator_joined = in_word or joined
                if in_word:
                    words.append(ShellWord(current, joined=joined, **flags))
            operator = next(op for op in _REDIRECT_OPERATORS if segment.startswith(op, index))
            index += len(operator)
            if operator in ("<", ">") and segment.startswith("&", index):
                operator += "&"
                index += 1
            words.append(ShellWord(prefix + operator, joined=operator_joined, redirect=True))
            buf, flags, in_word, quoted, joined = [], dict(_NO_FLAGS), False, False, True
            continue
        else:
            in_word = True
            if char == "\\":
                if index + 1 >= len(segment):
                    raise ValueError("No escaped character")
                buf.append(segment[index + 1])
                quoted = True
                index += 1
            elif char in "'\"":
                quote = char
                quoted = True
            else:
                flags["expands"] = flags["expands"] or _starts_expansion(segment, index)
                if char == "=" and not buf and segment[index + 1 : index + 2].isalpha():
                    flags["expands"] = True  # zsh ``=cmd`` expands to the command's path
                flags["glob"] = flags["glob"] or char in _GLOB_CHARS
                if index in brace_starts:
                    flags["brace"] = True
                if char == "~" and not buf:
                    flags["tilde"] = True
                buf.append(char)
        index += 1
    if quote is not None:
        raise ValueError("No closing quotation")
    if in_word:
        words.append(ShellWord("".join(buf), joined=joined, **flags))
    return words


def shlex_view(words: Iterable[ShellWord]) -> list[str]:
    """Rejoin glued words, giving what :func:`shlex.split` returns for the segment."""
    view: list[str] = []
    for word in words:
        if word.joined and view:
            view[-1] += word.text
        else:
            view.append(word.text)
    return view


def _mentions_destructive(text: str) -> bool:
    """Whether *text* names a push, a PR merge or a recursive rm, in linear time."""
    for command, action, harmless in _DESTRUCTIVE_TEXT_PATTERNS:
        actions = [match.start() for match in action.finditer(text)]
        if not actions:
            continue
        for run in _COMMAND_RUN_RE.finditer(text):
            position, end = run.span()
            if harmless is not None:
                for match in harmless.finditer(text, position, end):
                    position = match.end()
            if named := command.search(text, position, end):
                following = bisect_left(actions, named.end())
                if following < len(actions) and actions[following] <= end:
                    return True
    return False


_ANSI_C_QUOTE_RE = re.compile(r"\$'((?:[^'\\]|\\.)*)'")


def _decode_ansi_c(match: re.Match[str]) -> str:
    try:
        decoded = codecs.decode(match.group(1), "unicode_escape")
    except UnicodeDecodeError:
        decoded = match.group(1)
    return shlex.quote(decoded)


def _loose_words(text: str) -> list[str]:
    """Best-effort words of shell the splitter rejected, for a strictness floor.

    Decodes ``$'..'``, drops backslash-newlines, ignores here-document bodies,
    and splits shell punctuation into its own words.
    """
    text = text.replace("\\\n", "")
    if re.search(r"<<(?!<)", text):
        text = text.split("\n", 1)[0]
    text = _ANSI_C_QUOTE_RE.sub(_decode_ansi_c, text)
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return text.split()


def _unparseable(policy: ApprovalPolicy, text: str, roots: Sequence[str]) -> Classification:
    """Unparseable shell, never weaker than its readable parts.

    R3 when it names a push, a PR merge or a recursive rm; otherwise R2, raised
    by any redirect target or secret file the loose words reveal.
    """
    if protected := _protected_context(policy, text, []):
        return protected
    if _mentions_destructive(text):
        return Classification(RiskClass.R3, "r3.unresolved_destructive")
    result = Classification(RiskClass.R2, "r2.shell_unparseable")
    argv, redirects = _split_redirects(_loose_words(text))
    for kind, target in redirects:
        if target:
            result = riskier(result, _classify_path(policy, target, roots, write=kind == "write"))
    for word in argv:
        if word and not word.startswith("-") and _is_secret(policy, resolve_path(word, roots)):
            result = riskier(result, Classification(RiskClass.R3, "r3.secret_file"))
    return result


def _word_target(word: ShellWord) -> str:
    match = _REDIRECT_RE.match(word.text)
    return match.group(3) if match is not None and match.group(3) else word.text


def _unresolved_expansion(words: Iterable[ShellWord]) -> bool:
    """Whether a word's value is only known after shell expansion.

    Any ``$``/backtick or brace expansion, a ``~`` that does not resolve here,
    or a glob that is not workspace-relative (absolute, ``..``, ``~``) counts.
    """
    for word in words:
        if word.expands or word.brace:
            return True
        target = _word_target(word)
        if word.tilde and os.path.expanduser(target) == target:
            return True
        if word.glob and (
            os.path.isabs(target) or target.startswith("~") or ".." in target.split("/")
        ):
            return True
    return False


def _globs_overlap(first: str, second: str) -> bool:
    """Whether one name can match both globs; a ``[...]`` set counts as any character."""
    left = re.sub(r"\[[!^]?\]?[^\]]*\]", "?", first)
    right = re.sub(r"\[[!^]?\]?[^\]]*\]", "?", second)
    # ``row[j]``: the first ``i`` characters of *left* overlap the first ``j`` of *right*.
    row = [True]
    for char in right:
        row.append(row[-1] and char == "*")
    for left_char in left:
        current = [row[0] and left_char == "*"]
        for column, right_char in enumerate(right, 1):
            if left_char == "*" or right_char == "*":
                current.append(row[column] or current[column - 1])
            else:
                current.append(
                    row[column - 1] and ("?" in (left_char, right_char) or left_char == right_char)
                )
        row = current
    return row[-1]


def _secret_names(policy: ApprovalPolicy, directory: str, roots: Sequence[str]) -> list[str]:
    """Casefolded names of the secret files in *directory*, without dotfiles."""
    if any(char in _GLOB_CHARS for char in directory):
        return []
    try:
        names = os.listdir(resolve_path(directory or ".", roots))
    except OSError:
        return []
    return [
        name.casefold() for name in names if not name.startswith(".") and _is_secret(policy, name)
    ]


def _glob_may_hit_secret(
    policy: ApprovalPolicy, words: Iterable[ShellWord], roots: Sequence[str]
) -> bool:
    """Whether a glob word could expand to a secret file.

    A glob basename starting with ``.`` reaches dotfiles such as ``.env``; any
    other basename is matched against the secret patterns in both directions.
    A non-dot glob never matches a dotfile, as in the shell. ``*`` overlaps almost
    every pattern, so only globs without one (``id_rs?``) get the exact overlap test.
    """
    secrets: dict[str, list[str]] = {}
    for word in words:
        if not word.glob:
            continue
        target = _word_target(word).rstrip("/")
        basename = target.rsplit("/", 1)[-1].casefold()
        if basename.startswith("."):
            return True
        for pattern in policy.secret_path_patterns:
            if pattern.startswith("."):
                continue
            pattern = pattern.casefold()
            if (
                fnmatch.fnmatchcase(pattern, basename)
                or fnmatch.fnmatchcase(pattern.replace("*", ""), basename)
                or fnmatch.fnmatchcase(basename, pattern)
                or ("*" not in basename and _globs_overlap(basename, pattern))
            ):
                return True
        directory = target.rpartition("/")[0]
        if directory not in secrets:
            secrets[directory] = _secret_names(policy, directory, roots)
        if any(fnmatch.fnmatchcase(name, basename) for name in secrets[directory]):
            return True
    return False


def _glob_may_hit_protected(words: Iterable[ShellWord]) -> bool:
    """Whether a glob word could reach into ``.git`` or ``.omnigent`` (``.git/hook?``)."""
    guarded = (".git", ".omnigent")
    for word in words:
        if not word.glob:
            continue
        inside = False
        for part in _word_target(word).casefold().split("/"):
            if any(char in _GLOB_CHARS for char in part):
                if inside or (
                    part.startswith(".")
                    and any(fnmatch.fnmatchcase(name, part) for name in guarded)
                ):
                    return True
            inside = inside or part in guarded
    return False


def _long_command_floor(policy: ApprovalPolicy, command: str) -> Classification:
    """Lowest class of a command above the length limit, judged by its text alone."""
    if protected := _protected_context(policy, command):
        return protected
    if _mentions_destructive(command):
        return Classification(RiskClass.R3, "r3.unresolved_destructive")
    return Classification(RiskClass.R2, "r2.command_too_long")


_READ_ONLY_FLOOR = Classification(RiskClass.R0, "r0.shell_read")


def classify_command(
    policy: ApprovalPolicy,
    command: str,
    roots: Sequence[str],
    *,
    depth: int = 0,
    floor: Classification = _READ_ONLY_FLOOR,
) -> Classification:
    """Classify a shell command string by its riskiest segment, but at least as *floor*."""
    if depth > MAX_SHELL_NESTING:
        return Classification(RiskClass.R2, "r2.shell_nesting")
    unparseable = False
    try:
        segments = split_command_segments(command)
    except UnsupportedShellSyntax as exc:
        segments = exc.completed_segments
        unparseable = True
    result = floor
    if unparseable:
        result = riskier(result, _unparseable(policy, command, roots))
    if not segments and not unparseable:
        return Classification(RiskClass.R2, "r2.shell_unparseable")
    for segment in segments:
        result = riskier(result, _classify_segment(policy, segment, roots, depth, floor))
    if not unparseable and (protected := _program_input_context(policy, command, segments)):
        result = riskier(result, protected)
    return result


def _segment_invocation(segment: str) -> list[str]:
    try:
        return real_invocation_tokens(shlex.split(segment))
    except ValueError:
        return []


_PRINTERS = frozenset({"echo", "printf"})


def _program_input_context(
    policy: ApprovalPolicy, command: str, segments: Sequence[str]
) -> Classification | None:
    """Protected targets in text that a later program runs (``printf 'curl ...' | bash``).

    Read commands do not have their data checked on their own, so the text is checked
    here, once a shell or another program can execute it.
    """
    data_commands = _data_commands(policy)
    heads: list[str] = []
    # First protected target in the text checked so far, printed or in any segment.
    printed: Classification | None = None
    named: Classification | None = None
    checked = 0
    substituted = False
    offset = 0
    for index, segment in enumerate(segments):
        start = command.index(segment, offset)
        piped = "|" in command[offset:start].replace("||", "")
        offset = start + len(segment)
        real = _segment_invocation(segment)
        head = real[0].rsplit("/", 1)[-1] if real else ""
        heads.append(head)
        script = head in {"source", "."} or (
            head in SHELL_INTERPRETERS and unwrap_shell_command(real) is None
        )
        passive = head in data_commands or head == "tee"
        if not script and (passive or not piped):
            continue
        # ``bash <(printf ...)``: the substituted command follows the program.
        following = segments[index + 1 :] if segment.endswith("<") and not substituted else ()
        substituted = substituted or bool(following)
        # Each segment is checked once, so a long chain stays linear.
        while checked < index:
            if protected := _protected_context(policy, segments[checked]):
                named = named or protected
                if heads[checked] in _PRINTERS:
                    printed = printed or protected
            checked += 1
        if protected := (named if script and piped else printed):
            return protected
        if following and (protected := _protected_context(policy, "\n".join(following))):
            return protected
    return None


def _starts_with(tokens: Sequence[str], phrases: Iterable[tuple[str, ...]]) -> bool:
    return any(
        len(tokens) >= len(phrase) and tuple(tokens[: len(phrase)]) == phrase for phrase in phrases
    )


def _split_redirects(
    tokens: list[str], operators: Sequence[bool] | None = None
) -> tuple[list[str], list[tuple[str, str]]]:
    """Separate redirect targets (``> file``, ``2>>file``, ``< in``) from argv.

    :param operators: Per token, whether it is a real redirect operator (from
        :func:`shell_words`); a quoted ``">"`` is then an ordinary argument.
        Without it, any token shaped like a redirect counts.
    """
    argv: list[str] = []
    redirects: list[tuple[str, str]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        match = _REDIRECT_RE.match(token)
        if match is None or (operators is not None and not operators[index]):
            argv.append(token)
            index += 1
            continue
        operator, duplicate, target = match.group(1), match.group(2), match.group(3)
        if not target and index + 1 < len(tokens):
            if operators is None or not operators[index + 1]:
                target = tokens[index + 1]
                index += 1
        index += 1
        if operator in ("<<", "<<<"):
            continue  # here-document delimiter or here-string data, not a path
        if duplicate and _FD_TARGET_RE.match(target):
            continue  # ``2>&1``, ``>&-``: descriptor duplication
        # ``>&file`` and ``&>file`` write the file, like ``>file``.
        redirects.append(("read" if operator in ("<",) else "write", target))
    return argv, redirects


def _looks_like_path(token: str) -> bool:
    return "/" in token or token.startswith((".", "~")) or token in ("..", ".")


_SEARCH_VALUES = frozenset(
    ["-A", "-B", "-C", "-m", "--after-context", "--before-context", "--context", "--max-count"]
)
_READ_VALUES = {
    "grep": _SEARCH_VALUES
    | frozenset(
        [
            "-D",
            "-d",
            "--devices",
            "--directories",
            "--include",
            "--exclude",
            "--exclude-dir",
            "--exclude-from",
            "--binary-files",
            "--label",
            "--group-separator",
        ]
    ),
    "rg": _SEARCH_VALUES
    | frozenset(
        [
            "-t",
            "-T",
            "-g",
            "-j",
            "-M",
            "-E",
            "-r",
            "-d",
            "--type",
            "--type-not",
            "--type-add",
            "--type-clear",
            "--glob",
            "--iglob",
            "--threads",
            "--max-columns",
            "--encoding",
            "--replace",
            "--max-depth",
            "--max-filesize",
            "--color",
            "--colors",
            "--context-separator",
            "--field-context-separator",
            "--field-match-separator",
            "--path-separator",
            "--sort",
            "--sortr",
            "--engine",
            "--dfa-size-limit",
            "--regex-size-limit",
            "--hyperlink-format",
            "--ignore-file",
            "--pre",
            "--pre-glob",
            "--hostname-bin",
            "--generate",
        ]
    ),
    "jq": frozenset(
        ["-L", "--indent", "--arg", "--argjson", "--slurpfile", "--rawfile", "--argfile"]
    ),
    "sed": frozenset({"-l", "--line-length"}),
}
# Options of read commands whose value is a program that the command runs.
_READ_PROGRAM_OPTIONS = {
    "rg": ("--pre", "--hostname-bin"),
    "sort": ("--compress-program",),
}
_FIND_PROGRAM_ACTIONS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_FIND_PATTERNS = {
    "-name",
    "-iname",
    "-path",
    "-ipath",
    "-regex",
    "-iregex",
    "-lname",
    "-ilname",
    "-wholename",
    "-iwholename",
}


def _exists_in_roots(path: str, roots: Sequence[str]) -> bool:
    return any(os.path.exists(os.path.join(root, path)) for root in roots)


def _read_operands(
    head: str, args: list[str], roots: Sequence[str]
) -> tuple[list[str], list[str]]:
    files: list[str] = []
    expressions: list[str] = []
    needs_expression = head in {"grep", "rg", "sed", "jq"}
    options = True
    optional_context = False
    remaining = deque(args)

    def take() -> str:
        return remaining.popleft() if remaining else ""

    while remaining:
        arg = remaining.popleft()
        if options and arg == "--":
            options = False
            continue
        if options and arg.startswith("-") and arg != "-":
            if head == "test" and arg in {"-k", "-m"}:
                value = take()
                if _looks_like_path(value):
                    files.append(value)
            elif head == "find" and arg in _FIND_PATTERNS:
                take()
            elif head in _READ_VALUES:
                name, separator, value = arg.partition("=")
                if not arg.startswith("--"):
                    for index, letter in enumerate(arg[1:], 1):
                        name = "-" + letter
                        if (
                            name in _READ_VALUES[head]
                            or letter == "f"
                            or (letter == "e" and head != "jq")
                        ):
                            value = arg[index + 1 :]
                            separator = value
                            break
                if name in _READ_VALUES[head]:
                    if separator:
                        pass
                    elif head == "grep" and name == "--context":
                        # BSD grep takes its number only as ``--context=NUM``.
                        optional_context = True
                    elif head != "sed" or (remaining and remaining[0].isdigit()):
                        # BSD sed has a plain ``-l`` flag; the script follows it.
                        take()
                    if head == "jq" and name in {"--arg", "--argjson"}:
                        take()
                    elif head == "jq" and name in {"--slurpfile", "--rawfile", "--argfile"}:
                        files.append(take())
                    continue
                file_option = name == "-f" or _long_option(
                    name, "--from-file" if head == "jq" else "--file"
                )
                expression_option = head != "jq" and (
                    name == "-e"
                    or _long_option(name, "--expression" if head == "sed" else "--regexp")
                )
                if file_option or expression_option:
                    value = value if separator else take()
                    if file_option:
                        files.append(value)
                    else:
                        expressions.append(value)
                    needs_expression = False
            continue
        if needs_expression:
            expressions.append(arg)
            needs_expression = False
        elif _looks_like_path(arg) or not options:
            files.append(arg)
        elif head == "git":
            if _exists_in_roots(arg, roots):
                files.append(arg)
        elif head not in {"echo", "printf", "basename", "dirname", "which"}:
            files.append(arg)
    if optional_context and files and expressions and expressions[0].isdigit():
        # GNU grep reads ``--context 3 PATTERN file``; BSD grep reads ``3`` as the pattern.
        if not _looks_like_path(files[0]) and not _exists_in_roots(files[0], roots):
            files.pop(0)
    if head in {"grep", "rg"}:
        files.extend(value for value in expressions if _looks_like_path(value))
    return files, expressions


def _paths_class(
    policy: ApprovalPolicy,
    tokens: Iterable[str],
    roots: Sequence[str],
    *,
    write: bool,
    base: Classification,
) -> Classification:
    result = base
    for token in dict.fromkeys(tokens):
        if token.startswith("-"):
            continue
        if not write and not _looks_like_path(token):
            if _is_secret(policy, resolve_path(token, roots)):
                result = riskier(result, Classification(RiskClass.R3, "r3.secret_file"))
            continue
        result = riskier(result, _classify_path(policy, token, roots, write=write))
    return result


def _copy_destinations(args: Sequence[str], roots: Sequence[str]) -> list[str]:
    """Paths ``cp``, ``mv`` or ``ln`` create inside a destination directory.

    ``cp -r cfg/.omnigent .`` writes ``./.omnigent``, and ``cp -r cfg/. .`` writes
    every entry of ``cfg``.
    """
    operands = [arg for arg in args if not arg.startswith("-")]
    targets = [value for value in _option_values(args, ("--target-directory",), "t") if value]
    if targets:
        values = set(targets)
        operands = [arg for arg in operands if arg not in values]
        # Only one target directory is valid, and each is checked as a write anyway.
        targets = targets[-1:]
    elif len(operands) > 1:
        targets = [operands.pop()]
    else:
        targets = ["."]
    # GNU ``cp -rT cfg .`` copies the contents of ``cfg``, too.
    contents = "T" in _short_flags(args) or any(
        _long_option(arg, "--no-target-directory") for arg in args
    )
    created: list[str] = []
    for source in operands:
        name = os.path.basename(source.rstrip("/"))
        names = [] if name in ("", ".", "..") else [name]
        if contents or source.endswith("/") or not names:
            # BSD cp copies the contents of ``cfg/``, like ``cfg/.``.
            names += [entry for entry in (".git", ".omnigent") if _holds(source, entry, roots)]
        created += [os.path.join(target, name) for target in targets for name in names]
    return created


def _holds(directory: str, entry: str, roots: Sequence[str]) -> bool:
    return os.path.lexists(os.path.join(resolve_path(directory, roots), entry))


def _data_commands(policy: ApprovalPolicy) -> frozenset[str]:
    """Commands whose plain arguments are data: they are neither run nor contacted."""
    return policy.read_commands | policy.workspace_write_commands | {"git", "gh"}


def _option_values(args: Sequence[str], options: Iterable[str], short: str = "") -> list[str]:
    """Values of *options* (also abbreviated) and of one *short* option, up to ``--``."""
    names = tuple(options)
    values: list[str] = []
    for index, arg in enumerate(args):
        if arg == "--":
            break
        attached = ""
        if any(_long_option(arg, name) for name in names):
            attached = arg.partition("=")[2]
        elif short and (match := re.match(rf"^-[A-Za-z]*?{short}(.*)$", arg)):
            attached = match[1]
        else:
            continue
        values.append(attached or (args[index + 1] if index + 1 < len(args) else ""))
    return values


def _without_values(args: Sequence[str], options: frozenset[str]) -> list[str]:
    """*args* without the values of free-text *options* such as ``--message``."""
    kept: list[str] = []
    remaining = iter(args)
    for arg in remaining:
        name, equals, _value = arg.partition("=")
        if name.startswith("--") and any(_long_option(name, option) for option in options):
            if not equals:
                next(remaining, None)
        elif arg in options:
            next(remaining, None)
        elif arg[:2] not in options:
            kept.append(arg)
    return kept


_GIT_MESSAGE_OPTIONS = frozenset({"-m", "--message"})
# ``-m`` means something else elsewhere, e.g. ``git fetch -m`` is ``--multiple``.
_GIT_MESSAGE_SUBCOMMANDS = frozenset({"merge", "tag", "notes"})
_GH_TEXT_OPTIONS = frozenset(
    [
        "-b",
        "-t",
        "-n",
        "-S",
        "-q",
        "--body",
        "--title",
        "--notes",
        "--subject",
        "--description",
        "--search",
        "--jq",
    ]
)


def _git_programs_and_targets(
    policy: ApprovalPolicy, args: list[str]
) -> tuple[list[str], list[str]]:
    """Git arguments that git runs, and those that may name a remote host."""
    options, index = _git_global_options(args)
    programs = [value for name, value in options if name in {"-c", "--config-env", "--exec-path"}]
    if index >= len(args):
        return programs, []
    sub, rest = args[index], args[index + 1 :]
    if sub in policy.git_read_subcommands or sub in policy.git_local_write_subcommands:
        return programs, []
    programs += _option_values(
        rest,
        ("--exec", "--extcmd", "--upload-pack", "--receive-pack"),
        "x" if sub in {"rebase", "difftool"} else "",
    )
    if sub in {"config", "filter-branch"}:
        programs += rest
    for name, marker in (("bisect", "run"), ("submodule", "foreach")):
        if sub == name and marker in rest:
            programs += rest[rest.index(marker) + 1 :]
    if sub in _GIT_MESSAGE_SUBCOMMANDS:
        rest = _without_values(rest, _GIT_MESSAGE_OPTIONS)
    return programs, rest


def _protected_context(
    policy: ApprovalPolicy,
    segment: str,
    prefix: Sequence[str] = (),
    real: Sequence[str] = (),
    *,
    nested: bool = False,
) -> Classification | None:
    """Protected port, deploy or external send named by a command.

    The whole *segment* counts unless *real* is a known command whose arguments are
    data. Then only what is run or contacted counts: the *prefix* (environment and
    wrappers), arguments that name a program, and remote hosts.
    """
    programs = [segment]
    hosts: list[str] = []
    head = real[0].rsplit("/", 1)[-1] if real else ""
    # A program inside ``find -exec find -exec`` is judged by its whole text.
    if head in _data_commands(policy) and not (nested and head == "find"):
        args = list(real[1:])
        programs = [*prefix, real[0]]
        if head == "git":
            git_programs, hosts = _git_programs_and_targets(policy, args)
            programs += git_programs
        elif head == "gh":
            hosts = _without_values(args, _GH_TEXT_OPTIONS)
        elif head == "find":
            for child in _find_programs(args):
                if protected := _tokens_context(policy, shlex.join(child), child, nested=True):
                    return protected
        elif head == "less":
            programs += [arg for arg in args if arg.startswith(("+", "--le"))]
        else:
            programs += _option_values(args, _READ_PROGRAM_OPTIONS.get(head, ()))
        # ``NAME='|./deploy.sh'``: let the word patterns see each part of a value.
        programs += [re.sub(r"[^\w./:-]+", " ", word) for word in programs]
    commands = "\n".join(programs)
    # A bare number is an issue, a branch or a count; only ``host:PORT`` is a target.
    ports = " ".join(port for word in hosts for port in re.findall(r":\d+", word))
    if _mentions_protected_port(policy, f"{commands}\n{ports}"):
        return Classification(RiskClass.R3, "r3.protected_port")
    if any(pattern.search(commands) for pattern in policy.deploy_patterns):
        return Classification(RiskClass.R3, "r3.deploy")
    targets = "\n".join([commands, *hosts])
    if any(pattern.search(targets) for pattern in policy.external_send_patterns):
        return Classification(RiskClass.R3, "r3.external_send")
    return None


def _find_programs(args: Sequence[str]) -> list[list[str]]:
    """The command of each ``-exec``-style action, up to its ``;``."""
    programs: list[list[str]] = []
    current: list[str] | None = None
    for arg in args:
        if current is None:
            if arg in _FIND_PROGRAM_ACTIONS:
                current = []
                programs.append(current)
        elif arg == ";":
            current = None
        else:
            current.append(arg)
    return programs


def _tokens_context(
    policy: ApprovalPolicy, segment: str, tokens: list[str], *, nested: bool = False
) -> Classification | None:
    real = real_invocation_tokens(tokens)
    if real and is_unresolved_invocation(real):
        return _protected_context(policy, segment)
    prefix = tokens[: len(tokens) - len(real)]
    return _protected_context(policy, segment, prefix, real, nested=nested)


_NETWORK_REDIRECT_RE = re.compile(r"/dev/(?:tcp|udp)/([^/]*)/0*(.*)", re.DOTALL)


def _redirect_context(
    policy: ApprovalPolicy, redirects: Iterable[tuple[str, str]]
) -> Classification | None:
    """Protected targets of bash network redirects (``> /dev/tcp/localhost/6767``)."""
    for _kind, target in redirects:
        if match := _NETWORK_REDIRECT_RE.fullmatch(target):
            if protected := _protected_context(policy, f"{match[1]}:{match[2]}"):
                return protected
    return None


# Assignments that make a later command run a program or read another config.
_PROGRAM_ENVIRONMENT = frozenset(
    [
        "PATH",
        "LD_PRELOAD",
        "LD_AUDIT",
        "LD_LIBRARY_PATH",
        "BASH_ENV",
        "ZDOTDIR",
        "SHELL",
        "VISUAL",
        "SSH_ASKPASS",
        "RIPGREP_CONFIG_PATH",
        "BROWSER",
        "GH_BROWSER",
        "PROMPT_COMMAND",
        "PS4",
        "SHELLOPTS",
        "BASHOPTS",
        "CDPATH",
    ]
)
# Home and config directories, from which most programs load their settings.
_CONFIG_HOME_ENVIRONMENT = frozenset({"HOME", "GH_CONFIG_DIR"})
# Git reads its configuration, repository and helper programs from ``GIT_*``.
_SAFE_GIT_ENVIRONMENT = re.compile(
    r"GIT_(?:(?:AUTHOR|COMMITTER)_\w+|LFS_\w+|TERMINAL_PROMPT|OPTIONAL_LOCKS|MERGE_AUTOEDIT"
    r"|(?:LITERAL|GLOB|NOGLOB|ICASE)_PATHSPECS)"
)
_ASSIGNMENT_RE = re.compile(r"([A-Za-z_]\w*)=(.*)", re.DOTALL)
_HARMLESS_PROGRAMS = frozenset({"", "cat", "true", ":"})


def _ignores_config_home(policy: ApprovalPolicy, head: str, args: Sequence[str]) -> bool:
    """Commands that load no settings, or that run workspace code anyway (tests)."""
    if _starts_with([head, *args], policy.test_commands):
        return True
    return head != "less" and head in policy.read_commands | policy.workspace_write_commands


def _environment_class(
    policy: ApprovalPolicy, prefix: Sequence[str], real: Sequence[str]
) -> Classification | None:
    """Class of the assignments before a command, or of an ``export`` or ``printf -v``."""
    head = real[0].rsplit("/", 1)[-1] if real else ""
    words = [*prefix, *(real[1:] if head in {"export", "declare", "typeset"} else ())]
    result = None
    if head == "printf":
        values = list(real[1:])
        while values and values[0].startswith("-v"):
            option = values.pop(0)
            name = option[2:] or (values.pop(0) if values else "")
            if "[" in name:
                # A subscript (``PATH[0]``) can hold a substitution that bash runs.
                result = Classification(RiskClass.R2, "r2.command_environment")
            words.append(f"{name}={values[0] if values else ''}")
    env_options = wrapper_arguments(list(prefix), "env")
    if _option_values(env_options, ("--chdir",), "C") or _option_values(env_options, (), "P"):
        # ``env -C .git/hooks cp ...``: paths are relative to another directory;
        # ``env -P ./bin cat``: the program comes from another directory.
        result = Classification(RiskClass.R2, "r2.command_environment")
    for match in filter(None, map(_ASSIGNMENT_RE.fullmatch, words)):
        name, value = match.groups()
        if (
            re.fullmatch(r"GIT_CONFIG_KEY_\d+", name) and value.casefold() == "core.hookspath"
        ) or (name == "GIT_CONFIG_PARAMETERS" and "core.hookspath" in value.casefold()):
            return Classification(RiskClass.R3, "r3.git_hook_bypass")
        if name.endswith(("PAGER", "EDITOR")):
            risky = value not in _HARMLESS_PROGRAMS
        elif name.startswith("GIT_"):
            risky = _SAFE_GIT_ENVIRONMENT.fullmatch(name) is None
        elif name in _CONFIG_HOME_ENVIRONMENT or name.startswith("XDG_"):
            risky = not _ignores_config_home(policy, head, real[1:])
        elif name == "ENV":
            # Startup file of ``sh``; elsewhere a common setting such as ``ENV=test``.
            risky = head in SHELL_INTERPRETERS
        else:
            risky = name in _PROGRAM_ENVIRONMENT or name.startswith(("LESS", "DYLD_"))
        if risky:
            result = Classification(RiskClass.R2, "r2.command_environment")
    return result


_PROGRAM_DIRECTORIES = frozenset(
    ["/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/bin", "/opt/homebrew/bin"]
)


def _names_other_program(
    policy: ApprovalPolicy, prefix: Sequence[str], real: Sequence[str]
) -> bool:
    """Whether a path such as ``./cat`` only looks like a known command or wrapper."""
    programs = [
        word for word in prefix if not word.startswith("-") and not _ASSIGNMENT_RE.fullmatch(word)
    ]
    head = real[0].rsplit("/", 1)[-1] if real else ""
    if head in _data_commands(policy) | SHELL_INTERPRETERS | {"tee", "env"}:
        programs.append(real[0])
    return any(
        "/" in word and os.path.dirname(os.path.normpath(word)) not in _PROGRAM_DIRECTORIES
        for word in programs
    )


def _classify_segment(
    policy: ApprovalPolicy,
    segment: str,
    roots: Sequence[str],
    depth: int,
    floor: Classification,
) -> Classification:
    try:
        raw_tokens = shlex.split(segment)
        words = shell_words(segment)
    except ValueError:
        return _unparseable(policy, segment, roots)
    if shlex_view(words) != raw_tokens:
        return _unparseable(policy, segment, roots)
    if not raw_tokens:
        return Classification(RiskClass.R0, "r0.shell_empty")
    tokens, redirects = _split_redirects(
        [word.text for word in words], [word.redirect for word in words]
    )
    result = floor
    real = real_invocation_tokens(tokens)
    unresolved = _unresolved_expansion(words)
    protected = (
        _protected_context(policy, segment)
        if unresolved
        else _tokens_context(policy, segment, tokens) or _redirect_context(policy, redirects)
    )
    if protected:
        return protected
    prefix = tokens[: len(tokens) - len(real)]
    if unresolved:
        # The real argument is unknown, so in-workspace path checks prove nothing.
        result = (
            Classification(RiskClass.R3, "r3.unresolved_destructive")
            if _mentions_destructive(segment)
            else Classification(RiskClass.R2, "r2.unresolved_expansion")
        )
    # A match only means R2, so a segment that is R2 already skips the search.
    if result.risk_class.rank < RiskClass.R2.rank and _glob_may_hit_secret(policy, words, roots):
        result = riskier(result, Classification(RiskClass.R2, "r2.glob_secret"))
    writes = any(kind == "write" for kind, _target in redirects) or (
        bool(real) and real[0].rsplit("/", 1)[-1] in policy.workspace_write_commands | {"tee"}
    )
    if writes and _glob_may_hit_protected(words):
        result = riskier(result, Classification(RiskClass.R2, "r2.glob_protected"))
    for kind, target in dict.fromkeys(redirects):
        if not target:
            # ``cmd >`` with nothing after it (or a split ``>(...)``): the target is unknown.
            result = riskier(result, Classification(RiskClass.R2, "r2.shell_unparseable"))
            continue
        result = riskier(result, _classify_path(policy, target, roots, write=kind == "write"))
    privileged = any(
        token.rsplit("/", 1)[-1] in policy.privileged_commands for token in tokens[:3]
    )
    if privileged:
        result = riskier(result, Classification(RiskClass.R2, "r2.privileged"))
    if environment := _environment_class(policy, prefix, real):
        result = riskier(result, environment)
    # ``time -o FILE ls`` writes FILE.
    result = _write_options(
        policy, wrapper_arguments(prefix, "time"), roots, result, "--output", "o", "f"
    )
    if _names_other_program(policy, prefix, real):
        result = riskier(result, Classification(RiskClass.R2, "r2.other_program"))
    if not real:
        return result
    if is_unresolved_invocation(real):
        if _mentions_destructive(segment):
            return riskier(result, Classification(RiskClass.R3, "r3.unresolved_destructive"))
        return riskier(result, Classification(RiskClass.R2, "r2.shell_unresolved"))
    inner = unwrap_shell_command(real)
    if is_shell_interpreter(real) and any(
        word.lstrip("-").partition("=")[0] in {"rcfile", "init-file"}
        for word in real[1:]
        if word.startswith("-")
    ):
        result = riskier(result, Classification(RiskClass.R2, "r2.shell_interpreter"))
    if inner is not None:
        return riskier(
            result, classify_command(policy, inner, roots, depth=depth + 1, floor=floor)
        )
    if is_shell_interpreter(real):
        return riskier(result, Classification(RiskClass.R2, "r2.shell_interpreter"))
    return riskier(result, _classify_argv(policy, real, roots))


def _classify_argv(
    policy: ApprovalPolicy, argv: list[str], roots: Sequence[str]
) -> Classification:
    head = argv[0].rsplit("/", 1)[-1]
    words = [head, *argv[1:]]
    if head in policy.external_send_commands:
        return Classification(RiskClass.R3, "r3.external_send")
    if head == "git":
        return _classify_git(policy, argv[1:], roots)
    if head == "gh":
        return _classify_gh(policy, argv[1:])
    if _starts_with(words, policy.test_commands):
        return _paths_class(
            policy,
            _read_operands("test", argv[1:], roots)[0],
            roots,
            write=False,
            base=Classification(RiskClass.R1, "r1.test"),
        )
    if _starts_with(words, policy.install_commands):
        return Classification(RiskClass.R2, "r2.package_install")
    if head in policy.network_commands:
        return Classification(RiskClass.R2, "r2.network_command")
    if head == "rm":
        return _classify_rm(policy, argv[1:], roots)
    if head in policy.workspace_write_commands:
        base = Classification(RiskClass.R1, "r1.workspace_write")
        if head in {"cp", "mv", "ln"}:
            base = _write_options(policy, argv[1:], roots, base, "--target-directory", "t")
            for path in _copy_destinations(argv[1:], roots):
                created = _classify_path(policy, path, roots, write=True)
                if created.rule_id == "r3.protected_path":
                    base = riskier(base, created)
        return _paths_class(
            policy,
            argv[1:],
            roots,
            write=True,
            base=base,
        )
    if head in policy.read_commands:
        return _classify_read_command(policy, head, argv[1:], roots)
    # ``tee`` writes its argv to files.
    if head == "tee":
        file_args = [arg for arg in argv[1:] if not arg.startswith("-")]
        return _paths_class(
            policy,
            file_args,
            roots,
            write=True,
            base=Classification(RiskClass.R1, "r1.workspace_write"),
        )
    return Classification(RiskClass.R2, "r2.unknown_command")


def _long_option(arg: str, option: str) -> bool:
    name = arg.partition("=")[0]
    return len(name) > 2 and option.startswith(name) and name.startswith("--")


def _sed_regex_end(
    script: str, position: int, delimiter: str, last_class_ends: Mapping[str, int]
) -> tuple[int, bool, bool]:
    """Index after the closing delimiter (-1 without one), whether it is ambiguous, and
    whether a ``[...]`` reading is possible at all.

    BSD sed reads a delimiter inside ``[...]`` as a literal; GNU sed ends there.

    :param last_class_ends: Last index of ``:]``, ``.]`` and ``=]`` in *script* by first
        character; empty to read every ``[`` as a plain character.
    """
    early = -1
    in_set = False
    while position < len(script):
        char = script[position]
        if char == "\\":
            position += 1
        elif char == delimiter and not in_set:
            return position + 1, early >= 0, True
        elif char == delimiter and early < 0:
            early = position + 1
        elif (
            in_set
            and char == "["
            and last_class_ends.get(script[position + 1 : position + 2], -1) >= position + 2
        ):
            position = script.find(script[position + 1] + "]", position + 2) + 1
        elif in_set:
            in_set = char != "]"
        elif char == "[" and last_class_ends:
            in_set = True
            if script[position + 1 : position + 2] == "^":
                position += 1
            if script[position + 1 : position + 2] == "]":
                position += 1
        position += 1
    return early, True, False


_SED_SEPARATORS_RE = re.compile(r"[;\s{}]*")
_SED_LINE_ADDRESS_RE = re.compile(r"\d+|\$")
_SED_ADDRESS_GAP_RE = re.compile(r"[ \t]*,?[ \t]*")
_SED_NEGATION_RE = re.compile(r"!?[ \t]*")


def _match_end(pattern: re.Pattern[str], text: str, position: int) -> int:
    match = pattern.match(text, position)
    return match.end() if match else position


def _sed_action(script: str) -> str | None:
    """Return a write target, an empty string for other risks, or None for reads."""
    position = 0
    harmless: str | None = None
    # Emptied once a ``[`` stays open to the end: BSD sed rejects such a script, so
    # only the GNU reading is left, and no later expression is scanned to the end.
    last_class_ends: Mapping[str, int] = {char: script.rfind(char + "]") for char in ":.="}
    while position < len(script):
        position = _match_end(_SED_SEPARATORS_RE, script, position)
        for _ in range(2):
            if script[position : position + 1] == "/":
                position, ambiguous, closed = _sed_regex_end(
                    script, position + 1, "/", last_class_ends
                )
                if position < 0:
                    return ""
                last_class_ends = last_class_ends if closed else {}
                harmless = "" if ambiguous else harmless
            elif _SED_LINE_ADDRESS_RE.match(script, position):
                position = _match_end(_SED_LINE_ADDRESS_RE, script, position)
            else:
                break
            position = _match_end(_SED_ADDRESS_GAP_RE, script, position)
        position = _match_end(_SED_NEGATION_RE, script, position)
        if position == len(script):
            return harmless
        command = script[position]
        position += 1
        if command in "sy":
            if position == len(script):
                return ""
            delimiter = script[position]
            position += 1
            if command == "s":
                position, ambiguous, closed = _sed_regex_end(
                    script, position, delimiter, last_class_ends
                )
                if position < 0:
                    return ""
                last_class_ends = last_class_ends if closed else {}
                harmless = "" if ambiguous else harmless
            for _ in range(1 if command == "s" else 2):
                while position < len(script) and script[position] != delimiter:
                    position += 2 if script[position] == "\\" else 1
                if position >= len(script):
                    return ""
                position += 1
            if command == "s":
                while position < len(script) and script[position] in "gIpMi0123456789 \t":
                    position += 1
                if position < len(script) and script[position] in "we":
                    command = script[position]
                    position += 1
        elif command not in "wWpdqPnNDhHgGxl=":
            return ""
        if command in "wW":
            return script[position:].partition("\n")[0].strip()
        if command == "e":
            return ""
        while position < len(script) and script[position] in " \t":
            position += 1
        if position < len(script) and script[position] not in ";\n}":
            return ""
    return harmless


def _write_options(
    policy: ApprovalPolicy,
    args: list[str],
    roots: Sequence[str],
    base: Classification,
    option: str,
    short: str = "",
    stops: str = "",
) -> Classification:
    """Raise *base* by each value of a write option.

    :param stops: Short options that take the rest of a bundled word as their value.
    """
    for index, arg in enumerate(args):
        if arg == "--":
            break
        if (_long_option(arg, option) and "=" not in arg) or (short and arg == "-" + short):
            target = args[index + 1] if index + 1 < len(args) else ""
        elif _long_option(arg, option):
            target = arg.partition("=")[2]
        elif short and (match := re.match(rf"^-[^-{short}{stops}]*{short}(.*)$", arg)):
            target = match[1] or (args[index + 1] if index + 1 < len(args) else "")
        else:
            continue
        base = riskier(base, Classification(RiskClass.R2, "r2.write_option"))
        if target:
            base = riskier(base, _classify_path(policy, target, roots, write=True))
    return base


def _classify_read_command(
    policy: ApprovalPolicy, head: str, args: list[str], roots: Sequence[str]
) -> Classification:
    base = Classification(RiskClass.R0, "r0.read_command")
    if head == "cd":
        operands = [arg for arg in args if arg == "-" or not arg.startswith("-")]
        # ``cd`` alone or ``cd -`` moves to a directory the policy cannot see.
        if not operands or "-" in operands:
            return Classification(RiskClass.R2, "r2.cd_unknown_target")
        if any(_inside_git_directory(operand, roots) for operand in operands):
            # Later relative writes and git calls would hit hooks and config unseen.
            base = Classification(RiskClass.R2, "r2.cd_git_directory")
        elif any(_inside_policy_directory(operand, roots) for operand in operands):
            base = Classification(RiskClass.R2, "r2.cd_protected_directory")
        return _paths_class(policy, operands, roots, write=False, base=base)
    if head == "find" and any(
        arg in _FIND_PROGRAM_ACTIONS or arg == "-delete" or arg.startswith(("-fprint", "-fls"))
        for arg in args
    ):
        return Classification(RiskClass.R2, "r2.find_action")
    if head == "uniq":
        operands = _uniq_operands(args)
        result = _paths_class(policy, operands[:1], roots, write=False, base=base)
        if operands[1:]:
            written = Classification(RiskClass.R1, "r1.workspace_write")
            result = riskier(
                result, _paths_class(policy, operands[1:], roots, write=True, base=written)
            )
        return result
    files, expressions = _read_operands(head, args, roots)
    if head == "sed":
        in_place = any(
            re.match(r"^-[Enrsuz]*[iI]", arg) or _long_option(arg, "--in-place") for arg in args
        )
        result = _paths_class(policy, files, roots, write=in_place, base=base)
        if in_place:
            result = riskier(result, Classification(RiskClass.R2, "r2.sed_in_place"))
        # Script files and unrecognized options require review.
        if any(
            arg.startswith("-")
            and arg
            not in {
                "--",
                "--quiet",
                "--silent",
                "--regexp-extended",
                "--separate",
                "--null-data",
                "--posix",
                "--sandbox",
                "--debug",
            }
            and not re.fullmatch(r"-[Enrsuz]*(?:[el].*)?", arg)
            and not _long_option(arg, "--expression")
            and arg.partition("=")[0] != "--line-length"
            for arg in args
        ):
            result = riskier(result, Classification(RiskClass.R2, "r2.sed_action"))
        for script in expressions:
            target = _sed_action(script)
            if target is not None:
                result = riskier(result, Classification(RiskClass.R2, "r2.sed_action"))
                if target:
                    result = riskier(result, _classify_path(policy, target, roots, write=True))
        return result
    if head == "sort":
        base = _write_options(policy, args, roots, base, "--output", "o", "tkST")
    if head in {"less", "tree"}:
        base = _write_options(policy, args, roots, base, "--log-file", "o")
    if head == "less":
        base = _write_options(policy, args, roots, base, "--LOG-FILE", "O")
    if _option_values(args, _READ_PROGRAM_OPTIONS.get(head, ())) or (
        head == "less"
        and any(
            (arg.startswith("+") and any(char in arg for char in "!|#"))
            # A lesskey file or string can set ``LESSOPEN``.
            or arg.startswith("--le")
            or re.match(r"^-[A-Za-z]*k", arg)
            for arg in args
        )
    ):
        base = riskier(base, Classification(RiskClass.R2, "r2.external_program"))
    return _paths_class(policy, files, roots, write=False, base=base)


_UNIQ_VALUE_OPTIONS = ("--skip-fields", "--skip-chars", "--check-chars")


def _uniq_operands(args: list[str]) -> list[str]:
    """Operands of ``uniq [options] [input [output]]``."""
    operands: list[str] = []
    remaining = iter(args)
    for arg in remaining:
        if arg == "--":
            operands.extend(remaining)
        elif arg == "-" or not arg.startswith("-"):
            operands.append(arg)
        elif re.fullmatch(r"-[A-Za-z]*[fsw]", arg) or (
            "=" not in arg and any(_long_option(arg, option) for option in _UNIQ_VALUE_OPTIONS)
        ):
            next(remaining, None)
    return operands


def _classify_rm(policy: ApprovalPolicy, args: list[str], roots: Sequence[str]) -> Classification:
    recursive = any(
        arg in ("--recursive", "--force")
        or (
            arg.startswith("-")
            and not arg.startswith("--")
            and ("r" in arg or "R" in arg or "f" in arg)
        )
        for arg in args
    )
    targets = dict.fromkeys(arg for arg in args if not arg.startswith("-"))
    if not targets:
        return Classification(RiskClass.R1, "r1.workspace_write")
    result = Classification(RiskClass.R1, "r1.workspace_write")
    for target in targets:
        directory, slash, basename = target.rpartition("/")
        directory = directory or (slash or ".")
        if (
            recursive
            and basename
            and not basename.strip("*")
            and resolve_path(directory, roots) in roots
        ):
            # ``rm -rf *`` / ``rm -rf ./*`` empties the workspace root, like ``rm -rf .``.
            result = riskier(result, Classification(RiskClass.R3, "r3.rm_workspace_root"))
            continue
        if any(char in target for char in "*?[") and not _looks_like_path(target):
            target_class = _classify_path(policy, ".", roots, write=True)
        else:
            target_class = _classify_path(policy, target, roots, write=True)
        if target_class.rule_id == "r2.path_outside_roots" and recursive:
            target_class = Classification(RiskClass.R3, "r3.rm_outside_roots")
        if resolve_path(target, roots) in roots and recursive:
            target_class = Classification(RiskClass.R3, "r3.rm_workspace_root")
        result = riskier(result, target_class)
    return result


_GIT_GLOBAL_VALUE_OPTIONS = frozenset(
    {
        "-C",
        "-c",
        "--config-env",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--attr-source",
        "--shallow-file",
        "--super-prefix",
    }
)

# ---------------------------------------------------------------------------
# Git hook-bypass guard helpers (ECC-inspired)
#
# Design inspired by ECC block-no-verify.js
# (https://github.com/affaan-m/ECC, MIT licence,
# Copyright (c) 2026 Affaan Mustafa).
# Re-implemented from scratch in Python for Omnigent's server-side classifier.
# ---------------------------------------------------------------------------

# Subcommands that accept --no-verify but where -n does NOT mean --no-verify.
# (git push -n is --dry-run; git commit -n is --no-verify.)
_GIT_NO_VERIFY_SUBCOMMANDS: frozenset[str] = frozenset(
    {"commit", "push", "merge", "rebase", "cherry-pick", "am"}
)

# git config flags that scope the operation (take no extra value here).
_GIT_CONFIG_SCOPE_FLAGS: frozenset[str] = frozenset(
    {"--global", "--local", "--system", "--worktree"}
)
# git config flags that consume the NEXT token as a value.
_GIT_CONFIG_FILE_FLAGS: frozenset[str] = frozenset({"--file", "-f", "--blob"})
# git config flags that mark a read-only operation.
_GIT_CONFIG_READ_FLAGS: frozenset[str] = frozenset(
    {
        "--get",
        "--get-all",
        "--get-regexp",
        "--get-urlmatch",
        "--list",
        "-l",
        "--get-color",
        "--get-colorbool",
        "--includes",
        "--no-includes",
        "--show-origin",
        "--show-scope",
        "--type",
        "--bool",
        "--int",
        "--bool-or-int",
        "--path",
        "--expiry-date",
        "--null",
        "-z",
    }
)


def _is_hookspath_config_key(config_pair: str) -> bool:
    """Return True when a git -c KEY[=VALUE] pair targets core.hooksPath."""
    key, _, _ = config_pair.partition("=")
    return key.lower() == "core.hookspath"


def _git_config_has_hookspath_write(rest: list[str]) -> bool:
    """Return True when ``git config`` args write or remove ``core.hooksPath``.

    Read-only operations (``--get``, ``--list``, ``--get-regexp``, ...) are
    not flagged so an agent can still inspect the current hook path.
    """
    operands: list[str] = []
    is_read = False
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg in _GIT_CONFIG_READ_FLAGS:
            is_read = True
        elif arg in ("--unset", "--unset-all"):
            pass  # write op; fall through to operand-based detection
        elif arg in _GIT_CONFIG_SCOPE_FLAGS:
            pass  # scope flag, no value consumed
        elif arg in _GIT_CONFIG_FILE_FLAGS:
            i += 1  # consume the following value token
        elif arg.startswith("-"):
            pass  # unknown flag — ignore
        else:
            operands.append(arg)
        i += 1

    if is_read:
        return False
    # For --unset or a plain set, the first operand is the key name.
    # Allow --remove-section: it removes a whole section which is too coarse
    # to reliably attribute to hook-bypass intent.
    if operands[:1] in (["set"], ["unset"]):
        operands = operands[1:]
    return bool(operands) and operands[0].lower() == "core.hookspath"


def _git_global_options(args: Sequence[str]) -> tuple[list[tuple[str, str]], int]:
    """Options before the git subcommand, and the subcommand's index."""
    options: list[tuple[str, str]] = []
    index = 0
    while index < len(args) and args[index].startswith("-"):
        name, equals, value = args[index].partition("=")
        if name in _GIT_GLOBAL_VALUE_OPTIONS and not equals:
            index += 1
            value = args[index] if index < len(args) else ""
        options.append((name, value))
        index += 1
    return options, index


def _inside_git_directory(path: str, roots: Sequence[str]) -> bool:
    """Whether *path* is in a ``.git`` directory or a bare repository.

    Git run there uses that directory's own config, which may name programs.
    """
    current = resolve_path(path, roots)
    while path_inside_roots(current, roots):
        if os.path.basename(current).casefold() == ".git":
            return True
        if os.path.isfile(os.path.join(current, "HEAD")) and any(
            os.path.exists(os.path.join(current, name)) for name in ("objects", "commondir")
        ):
            return True
        current = os.path.dirname(current)
    return False


def _inside_policy_directory(path: str, roots: Sequence[str]) -> bool:
    """Whether *path* is in an ``.omnigent`` directory below a workspace root."""
    resolved = resolve_path(path, roots)
    return any(
        path_inside_roots(resolved, [root])
        and ".omnigent" in os.path.relpath(resolved, root).casefold().split(os.sep)
        for root in roots
    )


def _classify_git(policy: ApprovalPolicy, args: list[str], roots: Sequence[str]) -> Classification:
    result = Classification(RiskClass.R0, "r0.git_read")
    options, index = _git_global_options(args)
    for name, value in options:
        if name in ("-c", "--config-env"):
            # core.hooksPath overrides bypass hooks (R3); other overrides are R2.
            if _is_hookspath_config_key(value):
                result = riskier(result, Classification(RiskClass.R3, "r3.git_hook_bypass"))
            else:
                result = riskier(result, Classification(RiskClass.R2, "r2.git_config_override"))
        elif name == "--bare" or (name == "--exec-path" and value):
            result = riskier(result, Classification(RiskClass.R2, "r2.git_repository_override"))
        elif name in ("-C", "--git-dir", "--work-tree") and value:
            result = riskier(result, _classify_path(policy, value, roots, write=False))
            if name == "--git-dir":
                own = {resolve_path(os.path.join(root, ".git"), roots) for root in roots}
                foreign = resolve_path(value, roots) not in own
            else:
                foreign = name == "-C" and _inside_git_directory(value, roots)
            if foreign:
                result = riskier(
                    result, Classification(RiskClass.R2, "r2.git_repository_override")
                )
    if index >= len(args):
        return result
    sub, rest = args[index], args[index + 1 :]
    if any(pattern.search(f"git {sub}") for pattern in policy.deploy_patterns):
        return Classification(RiskClass.R3, "r3.deploy")
    if _git_discards_work(sub, rest):
        return riskier(result, Classification(RiskClass.R2, "r2.git_discard"))
    result = riskier(result, _git_path_operands(policy, sub, rest, roots))
    if result.risk_class is RiskClass.R3:
        return result
    if sub == "config" and _git_config_has_hookspath_write(rest):
        return riskier(result, Classification(RiskClass.R3, "r3.git_hook_bypass"))
    if sub in _GIT_NO_VERIFY_SUBCOMMANDS and any(
        arg.startswith("--no-v") and "--no-verify".startswith(arg) for arg in rest
    ):
        return riskier(result, Classification(RiskClass.R3, "r3.git_hook_bypass"))
    if sub == "push":
        return riskier(result, _classify_git_push(policy, rest))
    if sub == "merge" and any(arg in policy.protected_branches for arg in rest):
        # Merging a protected branch in is local; merging into one is pushed later.
        return riskier(result, Classification(RiskClass.R1, "r1.git_local_write"))
    if sub == "branch":
        if not rest or all(arg in ("--list", "-a", "-r", "-v", "-vv", "--all") for arg in rest):
            return result
        return riskier(result, Classification(RiskClass.R1, "r1.git_local_write"))
    if sub in policy.git_read_subcommands:
        result = _write_options(policy, rest, roots, result, "--output")
        if any(_long_option(arg, "--ext-diff") for arg in rest):
            result = riskier(result, Classification(RiskClass.R2, "r2.external_program"))
        return riskier(
            result,
            _paths_class(
                policy, _read_operands("git", rest, roots)[0], roots, write=False, base=result
            ),
        )
    if sub in policy.git_local_write_subcommands:
        # -n is --no-verify only for commit; for push -n is --dry-run.
        if sub == "commit" and any(re.match(r"^-[^-mFCctuS]*n", arg) for arg in rest):
            return riskier(result, Classification(RiskClass.R3, "r3.git_hook_bypass"))
        local = Classification(RiskClass.R1, "r1.git_local_write")
        if sub == "worktree":
            if rest[:1] == ["add"]:
                operands = [arg for arg in rest[1:] if not arg.startswith("-")]
                if operands:
                    local = riskier(local, _classify_path(policy, operands[0], roots, write=True))
            elif rest[:1] not in (["list"], ["prune"]):
                local = Classification(RiskClass.R2, "r2.git_worktree")
        return riskier(result, local)
    return riskier(result, Classification(RiskClass.R2, "r2.git_other"))


def _git_path_operands(
    policy: ApprovalPolicy, sub: str, rest: list[str], roots: Sequence[str]
) -> Classification:
    """Path checks for ``git add <path>`` and ``REV:path`` (``git show HEAD:.env``).

    Staging or printing a secret file is R3, like reading it.
    """
    result = Classification(RiskClass.R0, "r0.git_read")
    # Only read commands take ``REV:path``; a commit message may contain ``:``.
    reads_revisions = sub in policy.git_read_subcommands or sub == "cat-file"
    for arg in rest:
        if arg.startswith("-"):
            continue
        path = None
        if sub == "add":
            path = arg
        elif reads_revisions and ":" in arg and "://" not in arg:
            path = arg.split(":", 1)[1]
        if path:
            result = riskier(result, _classify_path(policy, path, roots, write=False))
    for path in _git_input_files(sub, rest):
        if path and path != "-":
            result = riskier(result, _classify_path(policy, path, roots, write=False))
    return result


def _git_input_files(sub: str, rest: list[str]) -> list[str]:
    """Files whose text git copies into a commit, its output or an error message."""
    files = _option_values(rest, ("--pathspec-from-file",))
    if sub == "blame":
        files += _option_values(rest, ("--contents", "--ignore-revs-file"))
    if sub in {"commit", "merge", "tag", "notes"}:
        files += _option_values(rest, ("--file",))
        # Skip bundles where an earlier letter takes the rest as its value (``-mFix``).
        short = "Ft" if sub == "commit" else "F"
        for index, arg in enumerate(rest):
            if arg == "--":
                break
            if match := re.match(rf"-[^-mCcuSFt]*[{short}](.*)", arg, re.DOTALL):
                files.append(match[1] or (rest[index + 1] if index + 1 < len(rest) else ""))
    if sub == "commit":
        files += _option_values(rest, ("--template",))
    return files


def _short_flags(args: Iterable[str]) -> set[str]:
    return {
        char
        for arg in args
        if arg.startswith("-") and not arg.startswith("--")
        for char in arg[1:]
    }


def _git_discards_work(sub: str, rest: list[str]) -> bool:
    """Local git commands that throw away uncommitted work, stashes or branches."""
    forced = any(_long_option(arg, "--force") for arg in rest)
    if sub == "clean":
        return not ("-n" in rest or "--dry-run" in rest)
    if sub == "reset":
        return any(arg in ("--hard", "--merge", "--keep") for arg in rest)
    if sub == "checkout":
        return "--" in rest or "." in rest or bool({"f"} & _short_flags(rest)) or forced
    if sub == "restore":
        return "--staged" not in rest or "--worktree" in rest
    if sub == "switch":
        return (
            forced
            or "f" in _short_flags(rest)
            or any(_long_option(arg, "--discard-changes") for arg in rest)
        )
    if sub == "stash":
        return rest[:1] in (["drop"], ["clear"])
    if sub == "branch":
        return bool({"D", "f", "M", "C"} & _short_flags(rest)) or forced
    return False


def _classify_git_push(policy: ApprovalPolicy, args: list[str]) -> Classification:
    # Git accepts any unambiguous prefix of a long option, e.g. ``--force-w``.
    for arg in args:
        # ``-o`` takes the rest of the word as its value.
        short = "" if arg.startswith("--") or arg[:1] != "-" else arg[1:].partition("o")[0]
        if "f" in short or any(
            _long_option(arg, option)
            for option in ("--force", "--force-with-lease", "--force-if-includes", "--mirror")
        ):
            return Classification(RiskClass.R3, "r3.force_push")
        if "d" in short or any(
            _long_option(arg, option) for option in ("--delete", "--all", "--branches", "--prune")
        ):
            return Classification(RiskClass.R3, "r3.push_delete")
    operands = [arg for arg in args if not arg.startswith("-")]
    refspecs = operands[1:]
    for refspec in refspecs:
        if refspec.startswith("+"):
            return Classification(RiskClass.R3, "r3.force_push")
        source, _, destination = refspec.partition(":")
        # Git completes ``heads/main`` to ``refs/heads/main`` on the remote.
        target = (destination or source).removeprefix("refs/").removeprefix("heads/")
        if refspec.startswith(":"):
            return Classification(RiskClass.R3, "r3.push_delete")
        if any(fnmatch.fnmatchcase(branch, target) for branch in policy.protected_branches):
            return Classification(RiskClass.R3, "r3.push_protected_branch")
    return Classification(RiskClass.R2, "r2.git_push")


def _classify_gh(policy: ApprovalPolicy, args: list[str]) -> Classification:
    words = []
    remaining = iter(args)
    for arg in remaining:
        if arg in {"-R", "--repo", "--hostname"}:
            next(remaining, None)
        elif not arg.startswith("-"):
            words.append(arg)
    if any(pattern.search(" ".join(["gh", *words[:2]])) for pattern in policy.deploy_patterns):
        return Classification(RiskClass.R3, "r3.deploy")
    if words[:2] == ["pr", "merge"]:
        return Classification(RiskClass.R3, "r3.gh_pr_merge")
    if _starts_with(words, policy.gh_read_subcommands):
        return Classification(RiskClass.R0, "r0.gh_read")
    if _starts_with(words, policy.gh_risky_subcommands):
        return Classification(RiskClass.R2, "r2.gh_write")
    return Classification(RiskClass.R2, "r2.gh_other")


# ── Decision ─────────────────────────────────────────────────────────


def _rule_matches(
    rule: ApprovalRule,
    tool_name: str,
    args: Mapping[str, Any],
    roots: Sequence[str],
) -> bool:
    if rule.tools and not _tool_glob(tool_name, rule.tools):
        return False
    if rule.command is not None:
        command = args.get("command")
        if not isinstance(command, str) or not _command_rule_matches(rule, command):
            return False
    if rule.path is not None:
        paths = _path_arguments(args)
        if not paths or not any(
            _glob_match(resolve_path(path, roots), rule.path) for path in paths
        ):
            return False
    return True


def _command_rule_matches(rule: ApprovalRule, command: str) -> bool:
    """An allow rule must match every segment; others match the command or any segment.

    So an allow for ``^git status`` cannot allow ``git status; curl ...``, and an
    allow never matches a command with substitutions or other unparseable parts.
    """
    pattern = rule.command
    if pattern is None:
        return True
    try:
        segments = split_command_segments(command)
        parsed = True
    except UnsupportedShellSyntax as exc:
        segments = exc.completed_segments
        parsed = False
    if rule.action == "allow":
        return parsed and bool(segments) and all(pattern.search(seg) for seg in segments)
    return pattern.search(command) is not None or any(pattern.search(seg) for seg in segments)


def decide(
    policy: ApprovalPolicy,
    tool_name: str,
    tool_input: Mapping[str, Any] | None,
    roots: Iterable[str],
) -> ApprovalDecision:
    """Classify a call and map it to an outcome.

    Configured rules are checked first; the first match wins. A project rule
    on an R3 call is clamped to ``deny``. Without a matching rule the class
    table decides.
    """
    resolved_roots = normalize_roots(roots)
    args = tool_input if isinstance(tool_input, Mapping) else {}
    classification = classify(policy, tool_name, args, resolved_roots)
    for rule in policy.rules:
        if not _rule_matches(rule, tool_name, args, resolved_roots):
            continue
        outcome = rule.action
        if classification.risk_class is RiskClass.R3 and rule.source == "project":
            outcome = "deny"
        return ApprovalDecision(
            risk_class=classification.risk_class,
            rule_id=rule.rule_id,
            outcome=outcome,
            policy_hash=policy.policy_hash,
        )
    return ApprovalDecision(
        risk_class=classification.risk_class,
        rule_id=classification.rule_id,
        outcome=policy.classes.get(classification.risk_class, "escalate"),
        policy_hash=policy.policy_hash,
    )
