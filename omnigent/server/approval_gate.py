"""Automatic approvals: decide a harness permission card before it exists (ADR-0012).

:func:`gate_harness_elicitation` runs inside
``_publish_and_wait_for_harness_elicitation`` before the card is published.
It classifies the gated call with :mod:`omnigent.policies.approval_policy`
from the tool name, structured tool input, the session's workspace roots,
and the project id only, then:

* ``allow`` returns an accept verdict. No card, no elicitation row.
* ``deny`` returns a decline verdict with the rule id as the reason.
* ``escalate`` with project member bots stores a ``pending_bot`` escalation
  (no human card), notifies every member, and waits for the first answer or
  the timeout. Without member bots the normal owner card is kept.

Every decision writes one ``approval_audit`` row and, when the manager
webhook is enabled, a ``session.decision_resolved`` lifecycle event.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shlex
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.policies.approval_policy import (
    ApprovalDecision,
    ApprovalPolicy,
    ApprovalPolicyError,
    RiskClass,
    decide,
    load_effective_policy,
    load_global_policy,
)
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
)
from omnigent.server.ask_user_question import structured_ask_user_question
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from omnigent.stores.approval_store import (
    PENDING_BOT,
    TIMEOUT,
    ApprovalStore,
    Escalation,
    ProjectMember,
)

_logger = logging.getLogger(__name__)

#: Returned by :func:`gate_harness_elicitation` when the normal card path applies.
NOT_GATED: Any = object()
OWNER_CARD: Any = object()

_NATIVE_PERMISSION_SUFFIX = "_native_permission"
_SDK_PERMISSION_SUFFIX = "_sdk_permission"
_OWNER_PERMISSION_POLICIES = frozenset(
    {
        "native_permission",
        "codex_native_hook_review",
        "codex_native_command_approval",
        "codex_native_file_change_approval",
        "codex_native_permissions_approval",
        "codex_native_apply_patch_approval",
    }
)
# ``(policy_name, phase)`` of the cards whose ``tool_name`` the harness or hook route vouches for.
# The Kimi SDK harness shares the Claude SDK policy name.
_PLAN_REVIEW_CARDS = frozenset(
    {
        ("claude_native_permission", "pre_tool_use"),
        ("kimi_native_permission", "pre_tool_use"),
        ("qwen_native_permission", "pre_tool_use"),
        ("claude_sdk_permission", "tool_call"),
        ("qwen_sdk_permission", "tool_call"),
    }
)
# Of those, the cards that ask a question without the ``ask_user_question`` form.
_PLAIN_QUESTION_CARDS = _PLAN_REVIEW_CARDS - {("claude_native_permission", "pre_tool_use")}
_SETTINGS_TTL_SECONDS = 5.0
_ESCALATION_POLL_SECONDS = 2.0
_SUMMARY_KEYS = ("file_path", "path", "notebook_path", "command", "url", "pattern", "glob")
_SUMMARY_MAX_CHARS = 500
# R3 rules that only mean something relative to workspace roots.
_ROOT_DEPENDENT_RULES = frozenset({"r3.rm_outside_roots", "r3.rm_workspace_root"})
_OWNER_CARD_TTL_SECONDS = 86_400.0


@dataclass(frozen=True)
class ApprovalSettings:
    """The ``approval_policy`` block of the server config.

    :param enabled: ``False`` turns the gate off; every card goes to the owner.
    :param escalation_timeout_seconds: Overrides the policy file when set.
    :param policy_file: Replacement for the packaged global policy. Only this
        file may change R3.
    """

    enabled: bool = True
    escalation_timeout_seconds: int | None = None
    policy_file: str | None = None


@dataclass(frozen=True)
class _DecisionContext:
    session_id: str
    project_id: str | None
    tool_name: str
    decision: ApprovalDecision


_settings_cache: tuple[float, ApprovalSettings] | None = None
# custom-lint: disable-next=workspace-scoped-cache -- keyed by server-config file path
_policy_cache: dict[str | None, tuple[float, ApprovalPolicy]] = {}
# custom-lint: disable-next=workspace-scoped-cache -- keyed by DB URI; queries scope by workspace
_stores: dict[str, ApprovalStore] = {}
_store_override: ApprovalStore | None = None
_stores_lock = threading.Lock()
_owner_cards: WorkspaceScopedCache[tuple[str, str], tuple[float, _DecisionContext | None]] = (
    WorkspaceScopedCache()
)
# Escalations this process is waiting on, by session; read by the session snapshot.
_waiting_by_session: WorkspaceScopedCache[str, dict[str, Escalation]] = WorkspaceScopedCache()


def pending_approvals_for(session_id: str) -> list[dict[str, Any]]:
    """Escalations of *session_id* still waiting on project bots (``pending_bot``)."""
    waiting = _waiting_by_session.get(_normal_id(session_id))
    if not waiting:
        return []
    return [escalation_payload(escalation) for escalation in list(waiting.values())]


def approval_settings() -> ApprovalSettings:
    """Read ``approval_policy`` from the server config, cached for a few seconds."""
    global _settings_cache
    now = time.monotonic()
    if _settings_cache is not None and now - _settings_cache[0] < _SETTINGS_TTL_SECONDS:
        return _settings_cache[1]
    from omnigent.server.server_config import load_server_config

    raw = load_server_config().get("approval_policy")
    settings = _parse_settings(raw if isinstance(raw, Mapping) else {})
    _settings_cache = (now, settings)
    return settings


def _parse_settings(raw: Mapping[str, Any]) -> ApprovalSettings:
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        _logger.error("approval_policy.enabled must be a boolean; keeping the gate on")
        enabled = True
    timeout = raw.get("escalation_timeout_seconds")
    if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, int)):
        _logger.error("approval_policy.escalation_timeout_seconds must be an integer; ignored")
        timeout = None
    policy_file = raw.get("policy_file")
    if policy_file is not None and not isinstance(policy_file, str):
        _logger.error("approval_policy.policy_file must be a path; ignored")
        policy_file = None
    return ApprovalSettings(
        enabled=enabled, escalation_timeout_seconds=timeout, policy_file=policy_file or None
    )


def global_policy(settings: ApprovalSettings | None = None) -> ApprovalPolicy:
    """Return the global policy, falling back to the packaged default on error."""
    active = settings or approval_settings()
    path = active.policy_file
    now = time.monotonic()
    cached = _policy_cache.get(path)
    if cached is not None and now - cached[0] < _SETTINGS_TTL_SECONDS:
        return cached[1]
    try:
        policy = load_global_policy(path)
    except ApprovalPolicyError:
        _logger.error(
            "approval_policy.policy_file %s is invalid; using the packaged default",
            path,
            exc_info=True,
        )
        policy = load_global_policy(None)
    _policy_cache[path] = (now, policy)
    return policy


def configure(store: ApprovalStore | None) -> None:
    """Pin the store used by the gate (tests), or clear the pin."""
    global _store_override
    _store_override = store


def reset_for_tests() -> None:
    """Drop every cache and pin."""
    global _settings_cache, _store_override
    _settings_cache = None
    _policy_cache.clear()
    _stores.clear()
    _owner_cards.clear()
    _waiting_by_session.clear()
    _store_override = None


def store_for(conversation_store: Any | None) -> ApprovalStore | None:
    """Return the approval store sharing *conversation_store*'s database."""
    if _store_override is not None:
        return _store_override
    store = conversation_store
    if store is None:
        try:
            from omnigent.runtime import get_conversation_store

            store = get_conversation_store()
        except RuntimeError:
            return None
    location = getattr(store, "storage_location", None)
    if not isinstance(location, str) or "://" not in location:
        return None
    with _stores_lock:
        found = _stores.get(location)
        if found is None:
            found = ApprovalStore(location)
            _stores[location] = found
        return found


def _is_owner_permission(params: ElicitationRequestParams) -> bool:
    # Codex also carries tool approvals in ordinary question envelopes.
    meta = getattr(params, "_meta", None)
    codex_kind = meta.get("codex_approval_kind") if isinstance(meta, dict) else None
    if (
        codex_kind == "plan_implementation"
        and params.policy_name == "codex_native_request_user_input"
    ):
        # The hook route marks Codex's "Implement this plan?" question by its request id.
        return False
    return params.policy_name in _OWNER_PERMISSION_POLICIES or codex_kind is not None


def is_permission_card(params: ElicitationRequestParams) -> bool:
    """Recognize permission envelopes even when the SDK omits the tool name."""
    return _is_owner_permission(params) or (params.policy_name or "").endswith(
        (_NATIVE_PERMISSION_SUFFIX, _SDK_PERMISSION_SUFFIX)
    )


def is_collaborative_question(params: ElicitationRequestParams) -> bool:
    """Only vouched questions and plan reviews can pass through a permission envelope.

    Reads stamped fields only: the preview and tool input are model-controlled.
    """
    if _is_owner_permission(params):
        return False
    tool_name = getattr(params, "tool_name", None)
    card = (params.policy_name, params.phase)
    if tool_name == "ExitPlanMode":
        return card in _PLAN_REVIEW_CARDS
    return tool_name == "AskUserQuestion" and (
        card in _PLAIN_QUESTION_CARDS
        or (
            params.phase == "pre_tool_use"
            and structured_ask_user_question(getattr(params, "ask_user_question", None))
            is not None
        )
    )


# ── Session context ─────────────────────────────────────────────────


def _session_context(
    conversation_store: Any, session_id: str
) -> tuple[str | None, list[str]] | None:
    """Return ``(project_id, workspace_roots)`` for *session_id*, or ``None``."""
    from omnigent.server.agent_project_scope import _root_conversation

    conversation = conversation_store.get_conversation(session_id, label_keys=())
    if conversation is None:
        return None
    root = _root_conversation(conversation_store, conversation) or conversation
    project_id = getattr(root, "project_id", None) or None
    roots = [
        path
        for path in (getattr(conversation, "workspace", None), getattr(root, "workspace", None))
        if isinstance(path, str) and path
    ]
    return project_id, roots


def session_project_id(conversation_store: Any, session_id: str) -> str | None:
    """Return the project of *session_id*'s root session."""
    context = _session_context(conversation_store, session_id)
    return context[0] if context is not None else None


def _effective_policy(
    store: ApprovalStore | None, project_id: str | None, roots: list[str]
) -> tuple[ApprovalPolicy, list[str]]:
    settings = approval_settings()
    policy = global_policy(settings)
    project_workspace = store.project_workspace(project_id) if store and project_id else None
    if project_workspace:
        roots = [*roots, project_workspace]
    from omnigent.server.admin_list import resolve_data_dir

    policy = load_effective_policy(
        policy,
        project_id=project_id,
        project_workspace=project_workspace,
        data_dir=resolve_data_dir(),
    )
    if settings.escalation_timeout_seconds is not None:
        from dataclasses import replace

        policy = replace(policy, escalation_timeout_seconds=settings.escalation_timeout_seconds)
    return policy, roots


def evaluate(
    conversation_store: Any,
    session_id: str,
    tool_name: str,
    tool_input: Mapping[str, Any] | None,
) -> tuple[ApprovalPolicy, ApprovalDecision | None, str | None] | None:
    """Decide one call for *session_id*.

    :returns: ``None`` for an unknown session. A missing decision keeps the
        policy available to distinguish questions from owner cards. Without
        workspace roots only root-independent R3 denials apply.
    """
    context = _session_context(conversation_store, session_id)
    if context is None:
        return None
    project_id, roots = context
    store = store_for(conversation_store)
    if not roots:
        policy, _roots = _effective_policy(store, project_id, [])
        decision = decide(policy, tool_name, tool_input, [])
        if decision.outcome != "deny" or decision.rule_id in _ROOT_DEPENDENT_RULES:
            return policy, None, project_id
        return policy, decision, project_id
    policy, roots = _effective_policy(store, project_id, roots)
    return policy, decide(policy, tool_name, tool_input, roots), project_id


def risk_class_for(
    conversation_store: Any,
    session_id: str,
    tool_name: str,
    tool_input: Mapping[str, Any] | None,
) -> RiskClass | None:
    """Risk class of a parked call, also for sessions without a workspace."""
    context = _session_context(conversation_store, session_id)
    if context is None:
        return None
    project_id, roots = context
    policy, roots = _effective_policy(store_for(conversation_store), project_id, roots)
    return decide(policy, tool_name, tool_input, roots).risk_class


_REDACTED = "[redacted]"
# Options whose value is a credential or a header that may carry one.
_SECRET_VALUE_OPTIONS = frozenset(
    {
        "--user",
        "--header",
        "--proxy-user",
        "--oauth2-bearer",
        "--cookie",
        "--token",
        "--password",
        "--pass",
        "--passwd",
        "--api-key",
        "--apikey",
        "--secret",
        "--auth",
        "--access-token",
        "--client-secret",
    }
)
# Short options that carry credentials for HTTP and database clients only
# (``git push -u`` and ``git checkout -b`` stay readable).
_CLIENT_SECRET_SHORT_OPTIONS = frozenset({"-u", "-U", "-H", "-b", "-E"})
# Per-client options whose separate next word is a password (``-p`` is a port elsewhere).
_CLIENT_PASSWORD_OPTIONS = {"sshpass": frozenset({"-p"}), "redis-cli": frozenset({"-a"})}
_CREDENTIAL_CLIENTS = frozenset(
    {
        "curl",
        "wget",
        "http",
        "https",
        "xh",
        "mysql",
        "psql",
        "redis-cli",
        "lftp",
        "ftp",
        "sshpass",
    }
)
_SECRET_WORD_RE = re.compile(r"(?i)token|secret|passw|pwd|api[_-]?key|auth|cred|cookie|bearer")
_HEADER_NAME_RE = re.compile(r"(?i)[a-z-]+")
_SECRET_HEADER_NAME_RE = re.compile(r"(?i)key|token|secret")
_ASSIGNMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.+)$")
# Commands can be long, so these patterns must stay linear on any input.
_URL_USERINFO_RE = re.compile(r"(://)[^/\s@]+@")
_URL_SECRET_NAME_RE = re.compile(r"(?i)token|key|secret|sig|password|auth")
# Longer commands are not parsed for bots; the summary keeps 500 characters anyway.
_MAX_REDACTED_COMMAND_CHARS = 65_536


def _redact_urls(text: str) -> str:
    text = _URL_USERINFO_RE.sub(lambda match: f"{match.group(1)}{_REDACTED}@", text)
    if "=" not in text:
        return text
    # Alternating query parts and delimiters: ``x?token``, ``=``, ``abc``, ``&``, ...
    parts = re.split(r"([=&#\s])", text)
    kept: list[str] = []
    hidden = False
    for index in range(0, len(parts), 2):
        part = parts[index]
        delimiter = parts[index + 1] if index + 1 < len(parts) else ""
        if hidden:
            if delimiter != "=":
                hidden = False
                kept.append(delimiter)
            continue
        kept.extend((part, delimiter))
        name = part if index and parts[index - 1] == "&" else part.partition("?")[2]
        following = parts[index + 2] if index + 2 < len(parts) else ""
        has_value = following or parts[index + 3 : index + 4] == ["="]
        if delimiter == "=" and has_value and _URL_SECRET_NAME_RE.search(name):
            kept.append(_REDACTED)
            hidden = True
    return "".join(kept)


# Text that is not valid shell is hidden only when it looks like it holds a credential.
_CREDENTIAL_TEXT_RE = re.compile(
    rf"(?i)\b(?:{'|'.join(sorted(_CREDENTIAL_CLIENTS))})\b|\bbearer\s"
)
_TEXT_WORD_RE = re.compile(r"(?<![\w-])([\w-]+)[\"']?(\s*[=:])?")


def _looks_like_credential_text(text: str) -> bool:
    """Whether *text* names an HTTP client, ``token: x`` or a ``--password`` option."""
    if _CREDENTIAL_TEXT_RE.search(text):
        return True
    return any(
        (
            match[2]
            or (
                match[1].startswith("-")
                and text[max(match.start() - 1, 0) : match.start()].isspace()
            )
        )
        and _SECRET_WORD_RE.search(match[1])
        for match in _TEXT_WORD_RE.finditer(text)
    )


def _redact_text(text: str, depth: int) -> str:
    """Redact an argument that may itself be a command (``ssh host "curl -u a:b h"``)."""
    from omnigent.policies.builtins._shell import split_command_segments

    if not re.search(r"\s", text):
        return _redact_urls(text)
    try:
        for segment in split_command_segments(text):
            shlex.split(segment)
    except ValueError:
        return _REDACTED if _looks_like_credential_text(text) else _redact_urls(text)
    redacted = redact_command(text, _depth=depth + 1)
    # Prose such as a commit message keeps its own quoting.
    return redacted if _REDACTED in redacted else text


def _is_secret_header(name: str) -> bool:
    """Whether *name*, the text before the first colon, is a header with a credential.

    Covers httpie-style words such as ``Authorization:Bearer x`` or ``X-Api-Key:...``.
    The name is checked in separate steps, so a long word takes linear time.
    """
    name = name.rstrip().lower()
    if name in ("authorization", "proxy-authorization", "cookie"):
        return True
    return (
        name.startswith("x-")
        and _HEADER_NAME_RE.fullmatch(name) is not None
        and _SECRET_HEADER_NAME_RE.search(name, 2) is not None
    )


def _redact_word(word: str, depth: int) -> str:
    header, colon, _ = word.partition(":")
    if colon and _is_secret_header(header):
        return f"{header}:{_REDACTED}"
    option, equals, value = word.partition("=")
    if equals and option.startswith("-"):
        if option in _SECRET_VALUE_OPTIONS or _SECRET_WORD_RE.search(option):
            return f"{option}={_REDACTED}"
        return f"{option}={_redact_text(value, depth)}"
    assignment = _ASSIGNMENT_RE.match(word)
    if assignment is not None:
        # Environment assignments (``KEY=value``) often carry credentials.
        return f"{assignment.group(1)}={_REDACTED}"
    return _redact_text(word, depth)


_PLAIN_COMMAND_RE = re.compile(r"[\w./+-]+")


def _first_word_only(command: str) -> str:
    """The command name, or the assigned name, of a command that is not parsed."""
    head = command.strip().split(maxsplit=1)
    if not head:
        return ""
    if assignment := _ASSIGNMENT_RE.match(head[0]):
        return f"{assignment.group(1)}={_REDACTED} {_REDACTED}"
    return f"{head[0]} {_REDACTED}" if _PLAIN_COMMAND_RE.fullmatch(head[0]) else _REDACTED


def redact_command(command: str, *, _depth: int = 0) -> str:
    """Drop credential values from a shell command shown to bots.

    Values of ``-u``/``-H``/``--token``-style options, ``KEY=value``
    assignments, URL userinfo and secret query parameters are replaced, also in
    arguments that are commands themselves (``ssh host "..."``). A command that
    does not split into words keeps only its first word, if that is a plain name.
    """
    from omnigent.policies.builtins._shell import (
        real_invocation_tokens,
        split_command_segments,
        unwrap_shell_command,
    )

    if _depth >= 5:
        return _REDACTED
    try:
        if len(command) > _MAX_REDACTED_COMMAND_CHARS:
            raise ValueError("command too long to redact")
        segments = split_command_segments(command)
        if segments and segments != [command.strip()]:
            parts: list[str] = []
            offset = 0
            for segment in segments:
                start = command.index(segment, offset)
                parts.extend((command[offset:start], redact_command(segment, _depth=_depth + 1)))
                offset = start + len(segment)
            parts.append(command[offset:])
            # Only copy whitespace and shell operators from the original command.
            if any(re.search(r"[^\s;|&()]", gap) for gap in parts[::2]):
                return _REDACTED
            return "".join(parts)
        words = shlex.split(command)
        invocation = real_invocation_tokens(words)
        inner = unwrap_shell_command(invocation) if invocation else None
        if inner is not None:
            if inner not in words:
                return _REDACTED
            index = words.index(inner, len(words) - len(invocation) + 1)
            words[index] = redact_command(inner, _depth=_depth + 1)
    except ValueError:
        if _depth:
            return _REDACTED
        return _first_word_only(command)
    names = {word.rsplit("/", 1)[-1] for word in words}
    client = bool(names & _CREDENTIAL_CLIENTS)
    secret_options = (
        _SECRET_VALUE_OPTIONS | _CLIENT_SECRET_SHORT_OPTIONS if client else _SECRET_VALUE_OPTIONS
    )
    for name in names & set(_CLIENT_PASSWORD_OPTIONS):
        secret_options = secret_options | _CLIENT_PASSWORD_OPTIONS[name]
    redacted: list[str] = []
    hide_next = False
    for word in words:
        if hide_next:
            redacted.append(_REDACTED)
            hide_next = False
            continue
        if client and len(word) > 2 and word[:2] in (_CLIENT_SECRET_SHORT_OPTIONS | {"-p"}):
            # Attached values: ``-uuser:pass``, ``-HAuthorization:...``, ``-pSECRET``.
            redacted.append(word[:2] + _REDACTED)
            continue
        if word in secret_options or (
            word.startswith("--") and "=" not in word and _SECRET_WORD_RE.search(word)
        ):
            redacted.append(word)
            hide_next = True
            continue
        redacted.append(_redact_word(word, _depth))
    return shlex.join(redacted)


def args_summary(tool_input: Mapping[str, Any] | None) -> dict[str, Any]:
    """Structured-argument summary for bots: paths, command, URL. No contents."""
    from omnigent.server.session_outbox import redact_summary

    summary: dict[str, Any] = {}
    if not isinstance(tool_input, Mapping):
        return summary
    for key in _SUMMARY_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            if key == "command":
                value = redact_command(value)
            elif key == "url":
                value = _redact_urls(value)
            summary[key] = redact_summary(value, max_chars=_SUMMARY_MAX_CHARS)
    return summary


# ── Audit and events ────────────────────────────────────────────────


def _audit(
    store: ApprovalStore | None,
    context: _DecisionContext,
    *,
    elicitation_id: str | None,
    outcome: str,
    decided_by: str,
) -> None:
    if store is None:
        _logger.warning("approval audit skipped: no database for session %s", context.session_id)
        return
    try:
        store.add_audit(
            at=time.time_ns() // 1_000_000,  # milliseconds, so same-second rows keep order
            session_id=context.session_id,
            elicitation_id=elicitation_id,
            project_id=context.project_id,
            tool_name=context.tool_name,
            risk_class=context.decision.risk_class.value,
            rule_id=context.decision.rule_id,
            outcome=outcome,
            decided_by=decided_by,
            policy_hash=context.decision.policy_hash,
        )
    except Exception:
        _logger.exception("approval audit write failed for session %s", context.session_id)
    _logger.info(
        "approval decision session=%s elicitation=%s class=%s rule=%s outcome=%s decided_by=%s",
        context.session_id,
        elicitation_id,
        context.decision.risk_class.value,
        context.decision.rule_id,
        outcome,
        decided_by,
    )


def _lifecycle_event(
    context: _DecisionContext,
    *,
    elicitation_id: str,
    action: str,
    outcome: str,
    decided_by: str,
) -> None:
    from omnigent.server import session_outbox

    approval = {
        "risk_class": context.decision.risk_class.value,
        "rule_id": context.decision.rule_id,
        "outcome": outcome,
        "decided_by": decided_by,
        "policy_hash": context.decision.policy_hash,
    }

    def _write() -> None:
        session_outbox.record_policy_decision(
            session_id=context.session_id,
            elicitation_id=elicitation_id,
            action=action,
            approval=approval,
        )

    session_outbox.schedule_outbox_write(_write)


def _record_decision(
    store: ApprovalStore | None,
    context: _DecisionContext,
    *,
    elicitation_id: str,
    action: str,
    outcome: str,
    decided_by: str,
) -> None:
    _audit(store, context, elicitation_id=elicitation_id, outcome=outcome, decided_by=decided_by)
    _lifecycle_event(
        context,
        elicitation_id=elicitation_id,
        action=action,
        outcome=outcome,
        decided_by=decided_by,
    )


def _context_for(escalation: Escalation) -> _DecisionContext:
    return _DecisionContext(
        session_id=escalation.session_id,
        project_id=escalation.project_id,
        tool_name=escalation.tool_name,
        decision=ApprovalDecision(
            risk_class=RiskClass(escalation.risk_class),
            rule_id=escalation.rule_id,
            outcome="escalate",
            policy_hash=escalation.policy_hash,
        ),
    )


def _deny_feedback(decision: ApprovalDecision) -> str:
    return (
        f"Denied by the approval policy (rule {decision.rule_id}, class "
        f"{decision.risk_class.value})."
    )


# ── Bot push ────────────────────────────────────────────


def escalation_payload(escalation: Escalation) -> dict[str, Any]:
    """Bot-facing view of an escalation: ids, class, rule, tool, argument summary."""
    from omnigent.util.public_base_url import configured_public_base_url

    path = f"/v1/sessions/{escalation.session_id}/elicitations/{escalation.id}/resolve"
    resolve: dict[str, Any] = {"method": "POST", "path": path, "actions": ["accept", "decline"]}
    base = configured_public_base_url()
    if base:
        resolve["url"] = f"{base.rstrip('/')}{path}"
    try:
        summary = json.loads(escalation.args_summary)
    except ValueError:
        summary = {}
    return {
        "elicitation_id": escalation.id,
        "session_id": escalation.session_id,
        "project_id": escalation.project_id,
        "risk_class": escalation.risk_class,
        "rule_id": escalation.rule_id,
        "tool_name": escalation.tool_name,
        "args_summary": summary,
        "status": escalation.status,
        "created_at": escalation.created_at,
        "deadline_at": escalation.deadline_at,
        "resolve": resolve,
    }


async def notify_members(
    store: ApprovalStore | None, escalation: Escalation, event_type: str
) -> list[str]:
    """Write *event_type* to the bot-push outbox for every member with a callback.

    The dispatcher delivers it; pull through ``approvals_pending`` stays the fallback.

    :returns: The inserted outbox event ids.
    """
    from omnigent.server import bot_push

    if store is None:
        return []
    location_uri = store.storage_location
    return await asyncio.to_thread(
        bot_push.publish,
        event_type=event_type,
        project_id=escalation.project_id,
        session_id=escalation.session_id,
        data=escalation_payload(escalation),
        dedupe_key=f"elicitation:{escalation.id}",
        message=escalation.id,
        location=location_uri,
    )


async def _notify_persisted_escalation(
    store: ApprovalStore, escalation: Escalation, event_type: str
) -> None:
    """A failed push must leave the committed request or verdict available via pull."""
    try:
        await notify_members(store, escalation, event_type)
    except Exception:
        _logger.exception("Failed to enqueue %s for %s", event_type, escalation.id)


def _raise_awaiting_decision(
    session_id: str, elicitation_id: str, params: ElicitationRequestParams, tool_name: str
) -> None:
    from omnigent.server import session_outbox

    request = {
        "mode": params.mode,
        "message": params.message,
        "phase": getattr(params, "phase", None),
        "policy_name": getattr(params, "policy_name", None),
        "tool_name": tool_name,
    }

    def _write() -> None:
        session_outbox.record_elicitation_raised(
            session_id=session_id, elicitation_id=elicitation_id, request=request
        )

    session_outbox.schedule_outbox_write(_write)


# ── Gate ────────────────────────────────────────────────────────────


def _result_for_status(escalation: Escalation) -> ElicitationResult:
    if escalation.status == "accept":
        return ElicitationResult(action="accept")
    if escalation.status == TIMEOUT:
        return ElicitationResult(
            action="decline",
            content={"feedback": "No project bot answered this approval request in time."},
        )
    return ElicitationResult(action="decline" if escalation.status != "cancel" else "cancel")


async def finalize(
    store: ApprovalStore | None,
    escalation: Escalation,
    *,
    status: str,
    decided_by: str,
) -> bool:
    """Claim an escalation for *status*, then audit and notify. First caller wins.

    :returns: ``True`` when this call resolved the escalation.
    """
    if store is None:
        return False
    claimed = await asyncio.to_thread(
        store.claim,
        escalation.id,
        status=status,
        decided_by=decided_by,
        now=int(time.time()),
        call_fingerprint=escalation.call_fingerprint,
    )
    if not claimed:
        return False
    context = _context_for(escalation)
    action = status if status != TIMEOUT else "decline"
    await asyncio.to_thread(
        _record_decision,
        store,
        context,
        elicitation_id=escalation.id,
        action=action,
        outcome=status,
        decided_by=decided_by,
    )
    resolved = await asyncio.to_thread(store.get_escalation, escalation.id)
    await _notify_persisted_escalation(store, resolved or escalation, "approval.resolved")
    from omnigent.server.routes._sessions.orchestration import _publish_elicitation_resolved

    _publish_elicitation_resolved(escalation.session_id, escalation.id, action=action)
    return True


async def expire_overdue(
    store: ApprovalStore | None, escalations: list[Escalation]
) -> list[Escalation]:
    """Decline ``pending_bot`` rows past their deadline as ``system:timeout``.

    The waiting hook normally does this; after a server restart nobody waits,
    so reads expire overdue rows instead. Returns the rows still pending.
    """
    now = time.time()
    live: list[Escalation] = []
    for escalation in escalations:
        if escalation.status == PENDING_BOT and escalation.deadline_at <= now:
            await finalize(store, escalation, status=TIMEOUT, decided_by="system:timeout")
            continue
        live.append(escalation)
    return live


def call_fingerprint(
    tool_name: str, tool_input: Mapping[str, Any] | None, params: ElicitationRequestParams
) -> str:
    """sha256 of the tool name and canonical input (the card preview without input).

    Harness elicitation ids can repeat for a different call (per-process
    counters, hashed request ids), so an escalation is resumed only for the
    same fingerprint.
    """
    if tool_input is not None:
        body = json.dumps(tool_input, sort_keys=True, separators=(",", ":"), default=str)
    else:
        body = "preview:" + str(getattr(params, "content_preview", "") or "")
    return hashlib.sha256(f"{tool_name}\0{body}".encode()).hexdigest()


def _foreign_id() -> OmnigentError:
    return OmnigentError(
        "This elicitation id belongs to another session's approval request.",
        code=ErrorCode.INVALID_INPUT,
    )


async def gate_harness_elicitation(
    request: Any,
    *,
    session_id: str,
    params: ElicitationRequestParams,
    elicitation_id: str,
    tool_name: str | None,
    tool_input: Mapping[str, Any] | None,
    conversation_store: Any | None,
    timeout_s: float,
) -> Any:
    """Decide a harness permission card before it is published.

    An unexpected error returns :data:`OWNER_CARD`,
    never an approval. Request errors (an id owned by another session) still
    reach the hook as 400.

    :returns: :data:`NOT_GATED` for a normal card, :data:`OWNER_CARD` for a
        permission fallback, an :class:`ElicitationResult` verdict, or
        ``None`` when the hook
        disconnected while bots were deciding (a retry with the same id
        and the same call resumes the wait).
    """
    try:
        result = await _gate(
            request,
            session_id=session_id,
            params=params,
            elicitation_id=elicitation_id,
            tool_name=tool_name,
            tool_input=tool_input,
            conversation_store=conversation_store,
            timeout_s=timeout_s,
        )
    except OmnigentError:
        raise
    except Exception:
        _logger.exception("approval gate failed for %s; showing the normal card", elicitation_id)
        result = OWNER_CARD
    if result is OWNER_CARD or isinstance(result, _DecisionContext):
        context = result if isinstance(result, _DecisionContext) else None
        _remember_owner_card(session_id, elicitation_id, context)
        return OWNER_CARD
    if result is NOT_GATED:
        # A new passthrough question can reuse an abandoned permission prompt's id.
        _owner_cards.pop((_normal_id(session_id), elicitation_id), None)
    return result


async def _gate(
    request: Any,
    *,
    session_id: str,
    params: ElicitationRequestParams,
    elicitation_id: str,
    tool_name: str | None,
    tool_input: Mapping[str, Any] | None,
    conversation_store: Any | None,
    timeout_s: float,
) -> Any:
    if not is_permission_card(params):
        return NOT_GATED
    # Only native hooks supply the call context needed for policy evaluation.
    if (
        not tool_name
        or params.phase != "pre_tool_use"
        or not (params.policy_name or "").endswith(_NATIVE_PERMISSION_SUFFIX)
        or not approval_settings().enabled
    ):
        return NOT_GATED if is_collaborative_question(params) else OWNER_CARD
    store = store_for(conversation_store)
    fingerprint = call_fingerprint(tool_name, tool_input, params)
    owner_session = _normal_id(session_id)
    reopen: Escalation | None = None
    if store is not None:
        existing = await asyncio.to_thread(store.get_escalation, elicitation_id)
        if existing is not None:
            if existing.session_id != owner_session:
                raise _foreign_id()
            if existing.call_fingerprint == fingerprint:
                # The same call again (a hook retry): resume or return its verdict.
                if existing.status == PENDING_BOT:
                    _owner_cards.pop((owner_session, elicitation_id), None)
                return await _wait_for_bots(request, store, existing, timeout_s)
            if existing.status == PENDING_BOT:
                await finalize(store, existing, status="cancel", decided_by="system:superseded")
                existing = await asyncio.to_thread(store.get_escalation, elicitation_id)
            reopen = existing
    if conversation_store is None:
        from omnigent.runtime import get_conversation_store

        conversation_store = get_conversation_store()
    evaluated = await asyncio.to_thread(
        evaluate, conversation_store, session_id, tool_name, tool_input
    )
    if evaluated is None:
        return OWNER_CARD
    policy, decision, project_id = evaluated
    if policy.is_passthrough(tool_name):
        return NOT_GATED
    if decision is None or not policy.enabled:
        return OWNER_CARD
    context = _DecisionContext(
        session_id=session_id, project_id=project_id, tool_name=tool_name, decision=decision
    )
    decided_by = f"policy:{decision.rule_id}"
    if decision.outcome == "allow":
        await asyncio.to_thread(
            _record_decision,
            store,
            context,
            elicitation_id=elicitation_id,
            action="accept",
            outcome="allow",
            decided_by=decided_by,
        )
        return ElicitationResult(action="accept")
    if decision.outcome == "deny":
        await asyncio.to_thread(
            _record_decision,
            store,
            context,
            elicitation_id=elicitation_id,
            action="decline",
            outcome="deny",
            decided_by=decided_by,
        )
        return ElicitationResult(action="decline", content={"feedback": _deny_feedback(decision)})
    members = (
        await asyncio.to_thread(store.project_members, project_id)
        if store is not None and project_id
        else []
    )
    if not members or store is None or project_id is None:
        await asyncio.to_thread(
            _audit,
            store,
            context,
            elicitation_id=elicitation_id,
            outcome="escalated_owner",
            decided_by=decided_by,
        )
        return context
    # Parsing a long command must not hold up the event loop.
    summary = await asyncio.to_thread(args_summary, tool_input)
    now = int(time.time())
    candidate = Escalation(
        id=elicitation_id,
        session_id=owner_session,
        project_id=project_id,
        tool_name=tool_name,
        args_summary=json.dumps(summary, separators=(",", ":")),
        risk_class=decision.risk_class.value,
        rule_id=decision.rule_id,
        policy_hash=decision.policy_hash,
        status=PENDING_BOT,
        decided_by=None,
        created_at=now,
        deadline_at=now + policy.escalation_timeout_seconds,
        decided_at=None,
        call_fingerprint=fingerprint,
    )
    if reopen is not None:
        reopened = await asyncio.to_thread(
            store.reopen_escalation, candidate, previous_fingerprint=reopen.call_fingerprint
        )
        escalation = reopened or await asyncio.to_thread(store.get_escalation, elicitation_id)
        created = reopened is not None
    else:
        escalation, created = await asyncio.to_thread(store.create_escalation, candidate)
    if escalation is None or escalation.session_id != owner_session:
        raise _foreign_id()
    if escalation.call_fingerprint != fingerprint:
        # A concurrent different call holds this id; let the owner decide this one.
        await asyncio.to_thread(
            _audit,
            store,
            context,
            elicitation_id=elicitation_id,
            outcome="escalated_owner",
            decided_by=decided_by,
        )
        return context
    if escalation.status == PENDING_BOT:
        _owner_cards.pop((owner_session, elicitation_id), None)
    if created:
        await asyncio.to_thread(
            _audit,
            store,
            context,
            elicitation_id=elicitation_id,
            outcome="escalated",
            decided_by=decided_by,
        )
        await _notify_persisted_escalation(store, escalation, "approval.requested")
        try:
            _raise_awaiting_decision(session_id, elicitation_id, params, tool_name)
        except Exception:
            _logger.exception("Failed to enqueue session.awaiting_decision for %s", elicitation_id)
    return await _wait_for_bots(request, store, escalation, timeout_s)


def _normal_id(session_id: str) -> str:
    from omnigent.util.uuid import normalize_uuid

    return normalize_uuid(session_id) or session_id


async def _wait_for_bots(
    request: Any, store: ApprovalStore, escalation: Escalation, timeout_s: float
) -> ElicitationResult | None:
    """Wait for the first answer, the deadline, or a hook disconnect."""
    if escalation.status != PENDING_BOT:
        return _result_for_status(escalation)
    from omnigent.server.routes._sessions.orchestration import _poll_request_disconnect

    elicitation_id = escalation.id
    future: asyncio.Future[ElicitationResult] = asyncio.get_running_loop().create_future()
    _harness_elicitation_registry[elicitation_id] = future
    _harness_elicitation_owners[elicitation_id] = _owner_session_id(escalation, request)
    disconnect = asyncio.create_task(_poll_request_disconnect(request))
    wait_until = time.monotonic() + max(0.0, timeout_s)
    waiting_key = _normal_id(escalation.session_id)
    _waiting_by_session.setdefault(waiting_key, {})[elicitation_id] = escalation
    try:
        while True:
            remaining_deadline = escalation.deadline_at - time.time()
            if remaining_deadline <= 0:
                current = await asyncio.to_thread(store.get_escalation, elicitation_id)
                if _superseded(escalation, current):
                    return _superseded_result()
                await finalize(store, escalation, status=TIMEOUT, decided_by="system:timeout")
                current = await asyncio.to_thread(store.get_escalation, elicitation_id)
                if _superseded(escalation, current):
                    return _superseded_result()
                return _result_for_status(current or escalation)
            slice_s = min(
                _ESCALATION_POLL_SECONDS, remaining_deadline, wait_until - time.monotonic()
            )
            if slice_s <= 0:
                return None
            # A cancelled or failed future carries no verdict; keep polling the row.
            broken = future.done() and (future.cancelled() or future.exception() is not None)
            waiters = {disconnect} if broken else {future, disconnect}
            done, _pending = await asyncio.wait(
                waiters, timeout=slice_s, return_when=asyncio.FIRST_COMPLETED
            )
            if future in done and not future.cancelled() and future.exception() is None:
                verdict = future.result()
                status = verdict.action if verdict.action in ("accept", "decline") else "cancel"
                await finalize(store, escalation, status=status, decided_by="user")
                current = await asyncio.to_thread(store.get_escalation, elicitation_id)
                if _superseded(escalation, current):
                    return _superseded_result()
                return _result_for_status(current) if current is not None else verdict
            if disconnect in done:
                return None
            current = await asyncio.to_thread(store.get_escalation, elicitation_id)
            if _superseded(escalation, current):
                return _superseded_result()
            if current is not None and current.status != PENDING_BOT:
                return _result_for_status(current)
    finally:
        if not disconnect.done():
            disconnect.cancel()
        waiting = _waiting_by_session.get(waiting_key)
        if waiting is not None and waiting.get(elicitation_id) is escalation:
            waiting.pop(elicitation_id, None)
            if not waiting:
                _waiting_by_session.pop(waiting_key, None)
        if _harness_elicitation_registry.get(elicitation_id) is future:
            _harness_elicitation_registry.pop(elicitation_id, None)
            _harness_elicitation_owners.pop(elicitation_id, None)


def _superseded_result() -> ElicitationResult:
    return ElicitationResult(action="cancel")


def _superseded(escalation: Escalation, current: Escalation | None) -> bool:
    """Whether the row now belongs to another call that reused this id."""
    return current is not None and current.call_fingerprint != escalation.call_fingerprint


def _owner_session_id(escalation: Escalation, request: Any) -> str:
    """The session id spelling the resolve route will use for this escalation."""
    path_params = getattr(request, "path_params", None) or {}
    raw = path_params.get("session_id") if isinstance(path_params, Mapping) else None
    if isinstance(raw, str) and _normal_id(raw) == escalation.session_id:
        return raw
    return escalation.session_id


# ── Owner cards (no member bots) ────────────────────────────────────


def _remember_owner_card(
    session_id: str, elicitation_id: str, context: _DecisionContext | None
) -> None:
    now = time.monotonic()
    for key, (created, _context) in list(_owner_cards.items()):
        if now - created > _OWNER_CARD_TTL_SECONDS:
            _owner_cards.pop(key, None)
    _owner_cards[_normal_id(session_id), elicitation_id] = (now, context)


def is_policy_owner_card(session_id: str, elicitation_id: str) -> bool:
    """Identify a policy fallback without consuming its pending audit context."""
    return (_normal_id(session_id), elicitation_id) in _owner_cards


def audit_owner_answer(
    conversation_store: Any | None,
    session_id: str,
    elicitation_id: str,
    action: Any,
    decided_by: str | None,
) -> None:
    """Audit the human answer to an R2 owner card the gate escalated."""
    entry = _owner_cards.pop((_normal_id(session_id), elicitation_id), None)
    if entry is None or entry[1] is None:
        return
    context = entry[1]
    outcome = action if action in ("accept", "decline", "cancel") else "cancel"
    _audit(
        store_for(conversation_store),
        context,
        elicitation_id=elicitation_id,
        outcome=str(outcome),
        decided_by=f"user:{decided_by}" if decided_by else "user",
    )


# ── Answer ACL ──────────────────────────────────────────────────────


def caller_account_id(request: Any) -> str | None:
    """The agent-account id behind this request, or ``None`` for a human."""
    scope = getattr(request, "scope", None) or {}
    account_id = scope.get("mcp_account_id")
    return account_id if isinstance(account_id, str) and account_id else None


def agent_decider(member: ProjectMember) -> str:
    """``agent:<account_id>/<handle>``."""
    return f"agent:{member.account_id}/{member.handle}"


def require_r3_not_approved(risk_class: str | RiskClass, action: str) -> None:
    """Raise 409 ``policy_denied`` when *action* would approve an R3 call."""
    value = risk_class.value if isinstance(risk_class, RiskClass) else risk_class
    if action == "accept" and value == RiskClass.R3.value:
        raise OmnigentError(
            "The approval policy denies this action; it cannot be approved.",
            code=ErrorCode.POLICY_DENIED,
        )


def policy_denied(reason: str) -> OmnigentError:
    """409 ``policy_denied`` for an approval that cannot be checked."""
    return OmnigentError(
        f"The approval policy cannot approve this: {reason}.", code=ErrorCode.POLICY_DENIED
    )


def already_resolved() -> OmnigentError:
    """409 ``already_resolved``."""
    return OmnigentError(
        "This approval request is already resolved.", code=ErrorCode.ALREADY_RESOLVED
    )
