"""Produce durable session-lifecycle events for the manager webhook.

Writes happen only while ``manager_webhook.enabled`` is true, so a default
install does not grow the outbox. A successful insert wakes the dispatcher
immediately; HTTP delivery stays on that background task.

``session.completed``, ``session.failed``, ``session.awaiting_decision``, and
``session.resumed`` use the upstream event names. ``session.decision_resolved``
is a fork extension emitted when a human verdict is recorded, so a receiver
can retract a prompt before the runner has consumed it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from typing import Any

from omnigent.db.db_models import current_workspace_id
from omnigent.db.utils import now_epoch
from omnigent.entities import SessionElicitation
from omnigent.runtime import pending_elicitations
from omnigent.runtime.telemetry import _REDACT_KEY_SUBSTRINGS
from omnigent.server.server_config import (
    MANAGER_WEBHOOK_EVENT_TYPES,
    ManagerWebhookConfig,
    ManagerWebhookConfigError,
    manager_webhook_config,
    webhook_public_base_url_or_none,
)
from omnigent.stores.session_lifecycle_store import SessionLifecycleStore
from omnigent.util.public_base_url import configured_public_base_url

_logger = logging.getLogger(__name__)

_EVENT_ID_NAMESPACE = uuid.UUID("6f1b7c3a-8d2e-4a5f-9c1b-2e3f4a5b6c7d")

_ELICITATION_REQUEST_ALLOWLIST = (
    "mode",
    "message",
    "requestedSchema",
    "url",
    "phase",
    "policy_name",
    "target_session_id",
    "tool_name",
)

_ELICITATION_DECISION_ALLOWLIST = (
    "action",
    "content",
)

_SAFE_FAILURE_MESSAGES: dict[str, str] = {
    "runner_disconnected": "The runner disconnected unexpectedly.",
    "runner_failed_to_start": "The runner failed to start.",
    "runner_error": "The runner reported an error.",
    "runner_rejected_event": "The runner rejected an event for this turn.",
    "harness_not_configured": "The agent's harness is not configured on the selected host.",
    "codex_turn_error": "The turn failed on the harness side.",
    "codex_reauth_required": "Re-authentication is required for this session.",
    "unknown": "The session turn failed.",
}
_DEFAULT_SAFE_FAILURE_MESSAGE = "The session turn failed."

# A short word after "bearer" or "authorization" is prose. A credential
# is a token-shaped value (16+ characters). Quoted JSON keys are included.
_SECRET_VALUE_RE = re.compile(
    r"(?i)"
    r"authorization\s*[:=]\s*(?:bearer\s+)?[A-Za-z0-9._~+/=-]{16,}"
    r"|(?:bearer\s+)[A-Za-z0-9._\-]{16,}"
    r"|sk-[A-Za-z0-9_\-]{8,}"
    r"|ghp_[A-Za-z0-9]+"
    r"|github_pat_[A-Za-z0-9_]+"
    r"|xox[baprs]-[A-Za-z0-9\-]+"
    r"|AKIA[0-9A-Z]{8,}"
    r"|(?:postgres|postgresql|mysql|mongodb|redis|amqp)://\S+"
    r"|[\"']?(?:api[_-]?key|token|secret|password)[\"']?\s*[=:]\s*[\"']?[^\s\"']+"
)

# Match a secret word as its own key, not as a substring of max_tokens
# or tokenizer. Underscore and hyphen separate words.
_SECRET_KEY_WORDS = frozenset(
    {
        "token",
        "secret",
        "password",
        "authorization",
        "credential",
        "apikey",
        "api_key",
        "api-key",
    }
)

# One worker so outbox inserts stay in publish order and off the event loop.
_OUTBOX_WRITER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="manager-webhook-outbox")

_FREE_TEXT_REQUEST_FIELDS = ("message", "requestedSchema", "url")

_RESOLVE_ACTIONS = ("accept", "decline", "cancel")

ContextLookup = Callable[[str], "SessionPushContext | None"]
SummaryLookup = Callable[[str], str | None]

_store: SessionLifecycleStore | None = None
_context_lookup: ContextLookup | None = None
_summary_lookup: SummaryLookup | None = None


@dataclass(frozen=True)
class SessionPushContext:
    """Session fields copied into an awaiting-decision payload."""

    title: str | None = None
    project_id: str | None = None
    project_name: str | None = None
    agent_name: str | None = None


@dataclass(frozen=True)
class DecisionWrite:
    """Result of persisting a human verdict.

    :param elicitation: Ledger row after the write.
    :param ownership_mismatch: True when the row belongs to another session.
        The verdict is left untouched in that case.
    """

    elicitation: SessionElicitation | None = None
    ownership_mismatch: bool = False


def configure(
    store: SessionLifecycleStore | None,
    *,
    context_lookup: ContextLookup | None = None,
    summary_lookup: SummaryLookup | None = None,
) -> None:
    """Wire the store and the publish-path listener, or clear both."""
    global _store, _context_lookup, _summary_lookup
    _store = store
    _context_lookup = context_lookup
    _summary_lookup = summary_lookup
    if store is None:
        pending_elicitations.remove_elicitation_lifecycle_listener(_on_elicitation_event)
        return
    pending_elicitations.add_elicitation_lifecycle_listener(_on_elicitation_event)


def reset_for_tests() -> None:
    """Clear the process-global store pointer between tests."""
    configure(None)


def _active_config() -> ManagerWebhookConfig | None:
    if _store is None:
        return None
    try:
        config = manager_webhook_config()
    except ManagerWebhookConfigError:
        _logger.warning("manager_webhook config invalid; skipping outbox write", exc_info=True)
        return None
    if not config.enabled:
        return None
    return config


def _key_is_secret(key: object) -> bool:
    """True when *key* is a credential name, not a nearby word.

    CamelCase is split on the hump, so ``apiToken`` matches and
    ``tokenizer`` does not. A key that is only a plural (``tokens``) or
    a camelCase plural (``accessTokens``) matches the singular word.
    ``max_tokens`` stays visible: that ``tokens`` part is already
    snake_case, which is the false positive this check ignores.
    """
    text = str(key)
    split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    lowered = split.lower()
    if lowered in _SECRET_KEY_WORDS:
        return True
    parts = [part for part in re.split(r"[^a-z0-9]+", lowered) if part]
    if "api" in parts and "key" in parts:
        return True
    if any(part in _SECRET_KEY_WORDS for part in parts):
        return True
    # A trailing s on every snake_case part would also hide max_tokens.
    hump = split != text
    if not hump and len(parts) != 1:
        return False
    return any(part.rstrip("s") in _SECRET_KEY_WORDS for part in parts)


def schedule_outbox_write(fn: Callable[[], None]) -> None:
    """Run *fn* off the event loop, in the order it was scheduled.

    With no running loop the write is inline, so sync callers (and the
    tests) can read the row immediately. A running loop uses one worker
    thread: SQLite stays off the loop, and two events keep their order.
    """

    def _safe() -> None:
        try:
            fn()
        except Exception:
            _logger.exception("manager webhook outbox write failed")

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _safe()
        return
    loop.run_in_executor(_OUTBOX_WRITER, copy_context().run, _safe)


def _notify() -> None:
    # Imported lazily: the dispatcher imports nothing from this module, but
    # keeping the edge one-way avoids an import cycle if that changes.
    from omnigent.server.manager_webhook_dispatcher import request_delivery

    request_delivery()


def _event_id(workspace_id: int, session_id: str, transition_key: str) -> str:
    name = f"{workspace_id}:{session_id}:{transition_key}"
    return uuid.uuid5(_EVENT_ID_NAMESPACE, name).hex


def _allowlist(source: dict[str, Any], allowed: tuple[str, ...]) -> dict[str, Any]:
    return {key: source[key] for key in allowed if key in source and source[key] is not None}


def _redact_denylist(value: dict[str, Any]) -> dict[str, Any]:
    return {
        key: (
            "[redacted]" if any(token in key.lower() for token in _REDACT_KEY_SUBSTRINGS) else item
        )
        for key, item in value.items()
    }


def _redact_text(text: str) -> str:
    return _SECRET_VALUE_RE.sub("[redacted]", text)


def _redact_strings(value: Any) -> Any:
    """Replace credential-shaped substrings. Mapping keys are kept."""
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, list):
        return [_redact_strings(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_strings(item) for key, item in value.items()}
    return value


def _redact_content(value: Any) -> Any:
    """Redact a verdict's content: secret-shaped keys and secret-shaped strings."""
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, list):
        return [_redact_content(item) for item in value]
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            if _key_is_secret(key):
                redacted[key] = "[redacted]"
            else:
                redacted[key] = _redact_content(item)
        return redacted
    return value


def _redact_request_fields(allowlisted: dict[str, Any]) -> dict[str, Any]:
    redacted = dict(allowlisted)
    for key in _FREE_TEXT_REQUEST_FIELDS:
        if key in redacted:
            redacted[key] = _redact_strings(redacted[key])
    return redacted


def redact_summary(text: str, *, max_chars: int) -> str:
    """Truncate *text* and replace credential-shaped substrings."""
    cleaned = _redact_text(text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 1:
        return "…"
    return cleaned[: max_chars - 1] + "…"


def _lookup_context(session_id: str) -> SessionPushContext:
    lookup = _context_lookup
    if lookup is None:
        return SessionPushContext()
    try:
        found = lookup(session_id)
    except Exception:  # context is optional; the outbox write still proceeds
        _logger.exception("manager webhook session context lookup failed for %s", session_id)
        return SessionPushContext()
    return found if found is not None else SessionPushContext()


def _lookup_summary(session_id: str, *, max_chars: int) -> str | None:
    lookup = _summary_lookup
    if lookup is None:
        return None
    try:
        text = lookup(session_id)
    except Exception:  # summary is optional; the outbox write still proceeds
        _logger.exception("manager webhook summary lookup failed for %s", session_id)
        return None
    if not text:
        return None
    return redact_summary(text, max_chars=max_chars)


def _resolve_descriptor(
    *,
    session_id: str,
    elicitation_id: str,
    public_base_url: str | None,
) -> dict[str, Any]:
    path = f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve"
    body: dict[str, Any] = {
        "method": "POST",
        "path": path,
        "body": {"action": "accept", "content": {}},
        "actions": list(_RESOLVE_ACTIONS),
    }
    if public_base_url:
        body["url"] = f"{public_base_url}{path}"
    return body


def build_awaiting_decision_data(
    *,
    session_id: str,
    elicitation_id: str,
    request: dict[str, Any],
    created_at: int,
    context: SessionPushContext,
    public_base_url: str | None,
) -> dict[str, Any]:
    """Self-contained ``session.awaiting_decision`` ``data`` object.

    ``request`` keeps the upstream allowlist so an existing receiver still
    finds ``data.request.message``. The surrounding fields are the fork's
    richer context: title, project, agent, schema, and the resolve route.
    """
    allowlisted = _redact_request_fields(_allowlist(request, _ELICITATION_REQUEST_ALLOWLIST))
    target = allowlisted.get("target_session_id")
    resolve_session = target if isinstance(target, str) and target else session_id
    data: dict[str, Any] = {
        "elicitation_id": elicitation_id,
        "created_at": created_at,
        "session_id": session_id,
        "target_session_id": resolve_session,
        "session_title": context.title,
        "project_id": context.project_id,
        "project_name": context.project_name,
        "agent_name": context.agent_name,
        "message": allowlisted.get("message"),
        "requestedSchema": allowlisted.get("requestedSchema"),
        "resolve": _resolve_descriptor(
            session_id=resolve_session,
            elicitation_id=elicitation_id,
            public_base_url=public_base_url,
        ),
        "request": allowlisted,
    }
    if public_base_url:
        data["web_url"] = f"{public_base_url}/approve/{resolve_session}/{elicitation_id}"
    return {key: value for key, value in data.items() if value is not None}


def build_completed_data(
    *,
    response_id: str,
    background_task_count: int | None,
    summary: str | None,
) -> dict[str, Any]:
    """``session.completed`` data. ``summary`` is omitted when empty."""
    payload: dict[str, Any] = {"response_id": response_id}
    if background_task_count is not None:
        payload["background_task_count"] = background_task_count
    if summary:
        payload["summary"] = summary
    return payload


def build_failed_data(
    *,
    response_id: str | None,
    error_code: str,
    error_message: str,
    summary_max_chars: int,
    quota: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``session.failed`` data.

    ``reason.message`` is a fixed safe string chosen by ``error_code``.
    ``summary`` is the truncated, credential-redacted error text when one
    was supplied.
    """
    safe_message = _SAFE_FAILURE_MESSAGES.get(error_code, _DEFAULT_SAFE_FAILURE_MESSAGE)
    reason = _redact_denylist({"code": str(error_code)[:64], "message": safe_message})
    payload: dict[str, Any] = {"reason": reason}
    if response_id:
        payload["response_id"] = response_id
    if error_message:
        payload["summary"] = redact_summary(error_message, max_chars=summary_max_chars)
    if quota is not None:
        payload["quota"] = quota
    return payload


def _record(
    *,
    config: ManagerWebhookConfig,
    session_id: str,
    event_type: str,
    transition_key: str,
    payload: dict[str, Any],
    now: int,
) -> bool:
    store = _store
    if store is None or event_type not in MANAGER_WEBHOOK_EVENT_TYPES:
        return False
    if not config.wants(event_type):
        return False
    workspace_id = current_workspace_id()
    _event, inserted = store.record_lifecycle_event(
        event_id=_event_id(workspace_id, session_id, transition_key),
        session_id=session_id,
        event_type=event_type,
        transition_key=transition_key,
        payload=json.dumps(payload, separators=(",", ":"), default=str),
        now=now,
    )
    if inserted:
        _notify()
    return inserted


def _push_to_bots(
    *,
    session_id: str,
    event_type: str,
    data: dict[str, Any],
    dedupe_key: str,
    message: str = "",
    top_level_only: bool = False,
) -> None:
    """Queue a bot-push delivery (ADR-0012). Independent of the manager webhook."""
    try:
        from omnigent.server import bot_push

        bot_push.publish_session_event(
            session_id=session_id,
            event_type=event_type,
            data=data,
            dedupe_key=dedupe_key,
            message=message,
            top_level_only=top_level_only,
        )
    except Exception:  # bot push must not break the lifecycle write
        _logger.exception("bot push outbox write failed for %s", session_id)


def record_provider_failover(session_id: str, decision: Mapping[str, Any]) -> None:
    """Announce an applied fallback decision; other routing decisions are ignored.

    :param decision: The fields of a ``routing_decision`` item.
    """
    if decision.get("router_source") != "fallback" or decision.get("applied") is not True:
        return
    _push_to_bots(
        session_id=session_id,
        event_type="provider.failover",
        data={
            "from_target": decision.get("from_target"),
            "to_target": decision.get("would_switch_to"),
            "reason": decision.get("reason"),
            "chain_id": decision.get("chain_id"),
        },
        dedupe_key=f"failover:{decision.get('decision_id') or uuid.uuid4().hex}",
        message="failover",
    )


def _final_message_has_result(session_id: str) -> bool:
    from omnigent.server.bot_push import has_result_block

    lookup = _summary_lookup
    if lookup is None:
        return False
    try:
        return has_result_block(lookup(session_id))
    except Exception:  # the check is optional; completion still records
        _logger.exception("final message lookup failed for %s", session_id)
        return False


def record_session_completed(
    *,
    session_id: str,
    response_id: str,
    background_task_count: int | None = None,
    summary: str | None = None,
) -> None:
    """Record ``session.completed`` for a turn that just went idle.

    Bot push also gets ``session.result_ready`` once per turn when the final
    assistant message of a top-level session has a ``RESULT`` block.
    """
    push_data = {"session_id": session_id, "response_id": response_id}
    _push_to_bots(
        session_id=session_id,
        event_type="session.completed",
        data=push_data,
        dedupe_key=f"turn:{response_id}:completed",
        message="completed",
    )
    if _final_message_has_result(session_id):
        _push_to_bots(
            session_id=session_id,
            event_type="session.result_ready",
            data=push_data,
            dedupe_key=f"turn:{response_id}:result_ready",
            message="result_ready",
            top_level_only=True,
        )
    config = _active_config()
    if config is None:
        return
    text = summary
    if text is None:
        text = _lookup_summary(session_id, max_chars=config.summary_max_chars)
    elif text:
        text = redact_summary(text, max_chars=config.summary_max_chars)
    _record(
        config=config,
        session_id=session_id,
        event_type="session.completed",
        transition_key=f"turn:{response_id}:completed",
        payload=build_completed_data(
            response_id=response_id,
            background_task_count=background_task_count,
            summary=text,
        ),
        now=now_epoch(),
    )


def record_session_failed(
    *,
    session_id: str,
    response_id: str | None,
    error_code: str,
    error_message: str,
    quota: dict[str, Any] | None = None,
) -> None:
    """Record ``session.failed``. The raw error is redacted before it is stored.

    ``quota`` (FR-011) is ``{reason, target, retry_after_at}`` when the failure
    was a credit, usage or rate limit; ``reason.code`` is unchanged.

    A turn id keeps the idempotent key ``turn:{response_id}:failed``. With
    no turn id, each failure gets its own key. A shared ``turn:none:failed``
    key would drop every later failure of the same session.
    """
    push_key = f"turn:{response_id}:failed" if response_id else f"failure:{uuid.uuid4().hex}"
    _push_to_bots(
        session_id=session_id,
        event_type="session.failed",
        data={
            "session_id": session_id,
            "response_id": response_id,
            "reason": {"code": str(error_code)[:64]},
            **({"quota": quota} if quota is not None else {}),
        },
        dedupe_key=push_key,
        message="failed",
    )
    config = _active_config()
    if config is None:
        return
    if error_message:
        _logger.info(
            "session.failed diagnostic (delivery uses a redacted summary): session_id=%s code=%s",
            session_id,
            error_code,
        )
    if response_id:
        transition_key = f"turn:{response_id}:failed"
    else:
        transition_key = f"failure:{uuid.uuid4().hex}"
    _record(
        config=config,
        session_id=session_id,
        event_type="session.failed",
        transition_key=transition_key,
        payload=build_failed_data(
            response_id=response_id,
            error_code=error_code,
            error_message=error_message,
            summary_max_chars=config.summary_max_chars,
            quota=quota,
        ),
        now=now_epoch(),
    )


def record_session_stalled(
    *,
    session_id: str,
    anchor_ms: int,
    seconds_since_last_event: float | None,
) -> None:
    """Record one ``session.stalled`` for this silence.

    The transition key is the silence anchor in milliseconds. A second
    tick of the same stall does not insert another row. After a restart
    the clock starts at discovery time, so the new anchor does not
    collide with a stall recorded by the previous process.
    """
    config = _active_config()
    if config is None:
        return
    payload: dict[str, Any] = {"session_id": session_id}
    if seconds_since_last_event is not None:
        payload["seconds_since_last_event"] = seconds_since_last_event
    _record(
        config=config,
        session_id=session_id,
        event_type="session.stalled",
        transition_key=f"stall:{anchor_ms}:stalled",
        payload=payload,
        now=now_epoch(),
    )


def record_session_recovered(*, session_id: str, anchor_ms: int) -> None:
    """Record one ``session.recovered`` for the stall anchor that just ended."""
    config = _active_config()
    if config is None:
        return
    _record(
        config=config,
        session_id=session_id,
        event_type="session.recovered",
        transition_key=f"stall:{anchor_ms}:recovered",
        payload={"session_id": session_id},
        now=now_epoch(),
    )


def _request_from_event(event: dict[str, Any]) -> dict[str, Any]:
    params = event.get("params")
    request = dict(params) if isinstance(params, dict) else {}
    tool_name = event.get("tool_name")
    if isinstance(tool_name, str) and tool_name:
        request.setdefault("tool_name", tool_name)
    return request


def record_elicitation_raised(
    *,
    session_id: str,
    elicitation_id: str,
    request: dict[str, Any],
) -> None:
    """Record the ledger row, and ``session.awaiting_decision`` when subscribed.

    The ledger is written when any of ``session.awaiting_decision``,
    ``session.decision_resolved``, or ``session.resumed`` is subscribed so
    the later verdict and resume events still have a row to anchor on. The
    outbox row is inserted only for ``session.awaiting_decision``. Bot push
    gets ``session.awaiting_decision`` with ids and the tool name only.
    """
    tool_name = request.get("tool_name")
    _push_to_bots(
        session_id=session_id,
        event_type="session.awaiting_decision",
        data={
            "session_id": session_id,
            "elicitation_id": elicitation_id,
            "tool_name": tool_name if isinstance(tool_name, str) else None,
        },
        dedupe_key=f"elicitation:{elicitation_id}:awaiting_decision",
        message=elicitation_id,
    )
    config = _active_config()
    store = _store
    if config is None or store is None:
        return
    wants_awaiting = config.wants("session.awaiting_decision")
    wants_decision = config.wants("session.decision_resolved")
    wants_resumed = config.wants("session.resumed")
    if not (wants_awaiting or wants_decision or wants_resumed):
        return
    now = now_epoch()
    allowlisted = _redact_request_fields(_allowlist(request, _ELICITATION_REQUEST_ALLOWLIST))
    workspace_id = current_workspace_id()
    transition_key = f"elicitation:{elicitation_id}:awaiting_decision"
    outbox_event_id: str | None = None
    outbox_payload: str | None = None
    if wants_awaiting:
        context = _lookup_context(session_id)
        data = build_awaiting_decision_data(
            session_id=session_id,
            elicitation_id=elicitation_id,
            request=request,
            created_at=now,
            context=context,
            public_base_url=config.public_base_url
            or webhook_public_base_url_or_none(
                configured_public_base_url(),
                allow_insecure_localhost=config.allow_insecure_localhost,
            ),
        )
        outbox_event_id = _event_id(workspace_id, session_id, transition_key)
        outbox_payload = json.dumps(data, separators=(",", ":"), default=str)
    _elicitation, _event, inserted = store.record_elicitation_raised(
        elicitation_id=elicitation_id,
        session_id=session_id,
        request_payload=json.dumps(allowlisted, separators=(",", ":"), default=str),
        outbox_event_id=outbox_event_id,
        transition_key=transition_key if wants_awaiting else None,
        outbox_payload=outbox_payload,
        now=now,
    )
    if inserted and wants_awaiting:
        _notify()


def record_decision(
    *,
    elicitation_id: str,
    session_id: str,
    decision: dict[str, Any],
    decided_by: str | None = None,
) -> DecisionWrite:
    """Persist a verdict and emit ``session.decision_resolved`` on the first write.

    A ledger row owned by a different session is left unchanged and reported
    as an ownership mismatch.
    """
    config = _active_config()
    store = _store
    if config is None or store is None or not elicitation_id:
        return DecisionWrite()
    existing = store.get_elicitation(elicitation_id)
    if existing is not None and existing.session_id != session_id:
        return DecisionWrite(elicitation=existing, ownership_mismatch=True)
    allowlisted = _allowlist(decision, _ELICITATION_DECISION_ALLOWLIST)
    if "content" in allowlisted:
        allowlisted["content"] = _redact_content(allowlisted["content"])
    now = now_epoch()
    transition_key = f"elicitation:{elicitation_id}:decision_resolved"
    workspace_id = current_workspace_id()
    wants_event = config.wants("session.decision_resolved")
    payload = {
        "elicitation_id": elicitation_id,
        "session_id": session_id,
        "target_session_id": session_id,
        "decision": allowlisted,
        "fork_extension": True,
    }
    row = store.record_decision(
        elicitation_id,
        decision_payload=json.dumps(allowlisted, separators=(",", ":"), default=str),
        decided_by=decided_by,
        now=now,
        outbox_event_id=_event_id(workspace_id, session_id, transition_key)
        if wants_event
        else None,
        outbox_transition_key=transition_key if wants_event else None,
        outbox_payload=(
            json.dumps(payload, separators=(",", ":"), default=str) if wants_event else None
        ),
    )
    if row is not None and row.decided_at == now and wants_event:
        _notify()
    return DecisionWrite(elicitation=row)


def record_policy_decision(
    *,
    session_id: str,
    elicitation_id: str,
    action: str,
    approval: dict[str, Any],
) -> bool:
    """Emit ``session.decision_resolved`` for an approval-policy decision.

    Covers automatic allow/deny, a member bot's answer, and the escalation
    timeout. *approval* carries ``risk_class``, ``rule_id``, ``outcome``,
    ``decided_by``, and ``policy_hash``; never tool arguments or secrets. A
    ledger row raised for the escalation is marked decided as well. The
    transition key matches :func:`record_decision`, so the event is emitted once.
    """
    config = _active_config()
    store = _store
    if config is None or store is None or not elicitation_id:
        return False
    now = now_epoch()
    decision = {"action": action if action in _RESOLVE_ACTIONS else "cancel"}
    if store.get_elicitation(elicitation_id) is not None:
        store.record_decision(
            elicitation_id,
            decision_payload=json.dumps(decision, separators=(",", ":")),
            decided_by=str(approval.get("decided_by") or "")[:128] or None,
            now=now,
        )
    payload = {
        "elicitation_id": elicitation_id,
        "session_id": session_id,
        "target_session_id": session_id,
        "decision": decision,
        "approval": _redact_denylist(dict(approval)),
        "fork_extension": True,
    }
    return _record(
        config=config,
        session_id=session_id,
        event_type="session.decision_resolved",
        transition_key=f"elicitation:{elicitation_id}:decision_resolved",
        payload=payload,
        now=now,
    )


def record_elicitation_resumed(*, elicitation_id: str) -> bool:
    """Record ``session.resumed`` once the runner or harness consumed the verdict."""
    config = _active_config()
    store = _store
    if config is None or store is None or not config.wants("session.resumed"):
        return False
    existing = store.get_elicitation(elicitation_id)
    if existing is None:
        return False
    decision_payload = json.loads(existing.decision_payload) if existing.decision_payload else {}
    now = now_epoch()
    transition_key = f"elicitation:{elicitation_id}:resumed"
    workspace_id = current_workspace_id()
    _row, _event, inserted = store.record_elicitation_resolved(
        elicitation_id,
        outbox_event_id=_event_id(workspace_id, existing.session_id, transition_key),
        transition_key=transition_key,
        outbox_payload=json.dumps(
            {"elicitation_id": elicitation_id, "decision": decision_payload},
            separators=(",", ":"),
            default=str,
        ),
        resolved_at=now,
    )
    if inserted:
        _notify()
    return inserted


def _owning_session(conversation_id: str, request: dict[str, Any]) -> str:
    target = request.get("target_session_id")
    if isinstance(target, str) and target:
        return target
    return conversation_id


def _on_elicitation_event(conversation_id: str, event: dict[str, Any]) -> None:
    """Publish-path listener. Does not replace the sub-agent observer slot."""
    event_type = event.get("type")
    elicitation_id = event.get("elicitation_id")
    if not isinstance(elicitation_id, str) or not elicitation_id:
        return
    if event_type == "response.elicitation_request":
        request = _request_from_event(event)
        owner = _owning_session(conversation_id, request)
        # Ancestor mirrors carry target_session_id of the child. Record once,
        # against the session that owns the resolve route.
        if owner != conversation_id:
            return

        def _raise() -> None:
            record_elicitation_raised(
                session_id=conversation_id,
                elicitation_id=elicitation_id,
                request=request,
            )

        schedule_outbox_write(_raise)
        return
    if event_type == "response.elicitation_resolved":
        action = event.get("action")
        decision: dict[str, Any] = {}
        if isinstance(action, str) and action in _RESOLVE_ACTIONS:
            decision["action"] = action
        else:
            decision["action"] = "cancel"
        content = event.get("content")
        if isinstance(content, dict):
            decision["content"] = content

        def _decide() -> None:
            record_decision(
                elicitation_id=elicitation_id,
                session_id=conversation_id,
                decision=decision,
            )

        schedule_outbox_write(_decide)
