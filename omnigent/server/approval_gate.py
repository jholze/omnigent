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
import json
import logging
import random
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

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

_PERMISSION_POLICY_SUFFIX = "_native_permission"
_SETTINGS_TTL_SECONDS = 5.0
_ESCALATION_POLL_SECONDS = 2.0
_WEBHOOK_TIMEOUT_SECONDS = 10.0
_WEBHOOK_ATTEMPTS = 3
_SUMMARY_KEYS = ("file_path", "path", "notebook_path", "command", "url", "pattern", "glob")
_SUMMARY_MAX_CHARS = 500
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
# custom-lint: disable-next=workspace-scoped-cache -- keyed by unguessable elicitation_id
_owner_cards: dict[str, tuple[float, _DecisionContext]] = {}
# custom-lint: disable-next=workspace-scoped-cache -- task objects
_background_tasks: set[asyncio.Task[None]] = set()
_webhook_transport: httpx.AsyncBaseTransport | None = None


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
    global _settings_cache, _store_override, _webhook_transport
    _settings_cache = None
    _policy_cache.clear()
    _stores.clear()
    _owner_cards.clear()
    _store_override = None
    _webhook_transport = None


def set_webhook_transport_for_tests(transport: httpx.AsyncBaseTransport | None) -> None:
    """Route account-webhook pushes through *transport* (a mock receiver)."""
    global _webhook_transport
    _webhook_transport = transport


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


def is_permission_card(params: ElicitationRequestParams, tool_name: str | None) -> bool:
    """Whether the card is a harness tool-permission prompt the gate decides."""
    policy_name = getattr(params, "policy_name", None)
    return (
        bool(tool_name)
        and getattr(params, "phase", None) == "pre_tool_use"
        and isinstance(policy_name, str)
        and policy_name.endswith(_PERMISSION_POLICY_SUFFIX)
    )


# ── Session context ─────────────────────────────────────────────────


def _session_context(
    conversation_store: Any, session_id: str
) -> tuple[str | None, list[str]] | None:
    """Return ``(project_id, workspace_roots)`` for *session_id*, or ``None``."""
    from omnigent.server.agent_project_scope import _root_conversation

    conversation = conversation_store.get_conversation(session_id)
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
) -> tuple[ApprovalPolicy, ApprovalDecision, str | None] | None:
    """Decide one call for *session_id*.

    :returns: ``None`` when the session is unknown or records no workspace.
        Without a workspace there is no root to judge "inside the workspace"
        against, so the caller keeps the existing card.
    """
    context = _session_context(conversation_store, session_id)
    if context is None or not context[1]:
        return None
    project_id, roots = context
    store = store_for(conversation_store)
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


def args_summary(tool_input: Mapping[str, Any] | None) -> dict[str, Any]:
    """Structured-argument summary for bots: paths, command, URL. No contents."""
    from omnigent.server.session_outbox import redact_summary

    summary: dict[str, Any] = {}
    if not isinstance(tool_input, Mapping):
        return summary
    for key in _SUMMARY_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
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


# ── Account webhook push ────────────────────────────────────────────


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


def _url_rejected(url: str) -> bool:
    from omnigent.server.agent_account_tokens import webhook_url_rejected

    return webhook_url_rejected(url)


async def _post_webhook(member: ProjectMember, event_type: str, data: dict[str, Any]) -> None:
    """POST one signed event to a member's ``webhook_url``. Best-effort with retries."""
    from omnigent.server import manager_webhook_signing as signing
    from omnigent.server.agent_account_tokens import derive_webhook_secret

    if not member.webhook_url:
        return
    if await asyncio.to_thread(_url_rejected, member.webhook_url):
        _logger.warning(
            "approval push skipped: account %s webhook_url rejected", member.account_id
        )
        return
    try:
        secret = derive_webhook_secret(member.account_id, member.secret_version)
    except RuntimeError:
        _logger.warning("approval push skipped: agent-account secret is not configured")
        return
    event_id = secrets.token_hex(16)
    body = json.dumps(
        {"type": event_type, "event_id": event_id, "data": data},
        separators=(",", ":"),
        default=str,
    )
    for attempt in range(1, _WEBHOOK_ATTEMPTS + 1):
        timestamp = int(time.time())
        headers = signing.build_headers(
            event_id=event_id,
            event_type=event_type,
            attempt=attempt,
            timestamp=timestamp,
            key_id=f"agent-account:{member.account_id}:{member.secret_version}",
            signature=signing.sign(
                secret=secret, timestamp=timestamp, event_id=event_id, raw_json_body=body
            ),
        )
        try:
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=_WEBHOOK_TIMEOUT_SECONDS,
                transport=_webhook_transport,
            ) as client:
                response = await client.post(member.webhook_url, content=body, headers=headers)
            if response.status_code < 300:
                return
            if 400 <= response.status_code < 500 and response.status_code != 429:
                _logger.info(
                    "approval push to account %s refused with %s",
                    member.account_id,
                    response.status_code,
                )
                return
        except httpx.HTTPError as exc:
            _logger.info("approval push to account %s failed: %s", member.account_id, type(exc))
        if attempt < _WEBHOOK_ATTEMPTS:
            await asyncio.sleep(min(30.0, (2**attempt) * random.uniform(0.5, 1.0)))


def _spawn(coro_factory: Callable[[], Any]) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(coro_factory())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def notify_members(
    store: ApprovalStore | None, escalation: Escalation, event_type: str
) -> list[ProjectMember]:
    """Push *event_type* to every member bot with a ``webhook_url``.

    Delivery runs in background tasks; this returns once they are scheduled.

    :returns: The members of the escalation's project at send time.
    """
    if store is None:
        return []
    members = await asyncio.to_thread(store.project_members, escalation.project_id)
    data = escalation_payload(escalation)
    for member in members:
        if member.webhook_url:
            _spawn(lambda member=member: _post_webhook(member, event_type, data))
    return members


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
        store.claim, escalation.id, status=status, decided_by=decided_by, now=int(time.time())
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
    await notify_members(store, resolved or escalation, "approval.resolved")
    from omnigent.server.routes._sessions.orchestration import _publish_elicitation_resolved

    _publish_elicitation_resolved(escalation.session_id, escalation.id, action=action)
    return True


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

    :returns: :data:`NOT_GATED` to publish the normal card; an
        :class:`ElicitationResult` verdict; or ``None`` when the hook
        disconnected while bots were deciding (a retry with the same id
        resumes the wait).
    """
    if not is_permission_card(params, tool_name) or tool_name is None:
        return NOT_GATED
    if not approval_settings().enabled:
        return NOT_GATED
    store = store_for(conversation_store)
    if store is not None:
        existing = await asyncio.to_thread(store.get_escalation, elicitation_id)
        if existing is not None and existing.session_id == _normal_id(session_id):
            return await _wait_for_bots(request, store, existing, timeout_s)
    if conversation_store is None:
        from omnigent.runtime import get_conversation_store

        conversation_store = get_conversation_store()
    evaluated = await asyncio.to_thread(
        evaluate, conversation_store, session_id, tool_name, tool_input
    )
    if evaluated is None:
        return NOT_GATED
    policy, decision, project_id = evaluated
    if policy.is_passthrough(tool_name):
        return NOT_GATED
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
        _remember_owner_card(elicitation_id, context)
        return NOT_GATED
    now = int(time.time())
    escalation, created = await asyncio.to_thread(
        store.create_escalation,
        Escalation(
            id=elicitation_id,
            session_id=session_id,
            project_id=project_id,
            tool_name=tool_name,
            args_summary=json.dumps(args_summary(tool_input), separators=(",", ":")),
            risk_class=decision.risk_class.value,
            rule_id=decision.rule_id,
            policy_hash=decision.policy_hash,
            status=PENDING_BOT,
            decided_by=None,
            created_at=now,
            deadline_at=now + policy.escalation_timeout_seconds,
            decided_at=None,
        ),
    )
    if created:
        await asyncio.to_thread(
            _audit,
            store,
            context,
            elicitation_id=elicitation_id,
            outcome="escalated",
            decided_by=decided_by,
        )
        await notify_members(store, escalation, "approval.requested")
        _raise_awaiting_decision(session_id, elicitation_id, params, tool_name)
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
    try:
        while True:
            remaining_deadline = escalation.deadline_at - time.time()
            if remaining_deadline <= 0:
                await finalize(store, escalation, status=TIMEOUT, decided_by="system:timeout")
                current = await asyncio.to_thread(store.get_escalation, elicitation_id)
                return _result_for_status(current or escalation)
            slice_s = min(
                _ESCALATION_POLL_SECONDS, remaining_deadline, wait_until - time.monotonic()
            )
            if slice_s <= 0:
                return None
            done, _pending = await asyncio.wait(
                {future, disconnect}, timeout=slice_s, return_when=asyncio.FIRST_COMPLETED
            )
            if future in done and future.exception() is None:
                verdict = future.result()
                status = verdict.action if verdict.action in ("accept", "decline") else "cancel"
                await finalize(store, escalation, status=status, decided_by="user")
                current = await asyncio.to_thread(store.get_escalation, elicitation_id)
                return _result_for_status(current) if current is not None else verdict
            if disconnect in done:
                return None
            current = await asyncio.to_thread(store.get_escalation, elicitation_id)
            if current is not None and current.status != PENDING_BOT:
                return _result_for_status(current)
    finally:
        if not disconnect.done():
            disconnect.cancel()
        if _harness_elicitation_registry.get(elicitation_id) is future:
            _harness_elicitation_registry.pop(elicitation_id, None)
            _harness_elicitation_owners.pop(elicitation_id, None)


def _owner_session_id(escalation: Escalation, request: Any) -> str:
    """The session id spelling the resolve route will use for this escalation."""
    path_params = getattr(request, "path_params", None) or {}
    raw = path_params.get("session_id") if isinstance(path_params, Mapping) else None
    if isinstance(raw, str) and _normal_id(raw) == escalation.session_id:
        return raw
    return escalation.session_id


# ── Owner cards (no member bots) ────────────────────────────────────


def _remember_owner_card(elicitation_id: str, context: _DecisionContext) -> None:
    now = time.monotonic()
    for key, (created, _context) in list(_owner_cards.items()):
        if now - created > _OWNER_CARD_TTL_SECONDS:
            _owner_cards.pop(key, None)
    _owner_cards[elicitation_id] = (now, context)


def audit_owner_answer(
    conversation_store: Any | None, elicitation_id: str, action: Any, decided_by: str | None
) -> None:
    """Audit the human answer to an R2 owner card the gate escalated."""
    entry = _owner_cards.pop(elicitation_id, None)
    if entry is None:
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


def already_resolved() -> OmnigentError:
    """409 ``already_resolved``."""
    return OmnigentError(
        "This approval request is already resolved.", code=ErrorCode.ALREADY_RESOLVED
    )
