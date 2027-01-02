"""Weekly MCP feedback digest: rank friction signals and say how to fix each one.

:func:`build_digest` is pure and deterministic. :func:`mine_sys_tool_errors`
reads ``{"error": ...}`` outputs of in-session ``sys_*`` tools from stored
conversation items. :func:`maybe_deliver_digests` writes the digest to each
owner's "MCP Feedback" Space and Inbox at most once a week, without a model
turn; it runs after an ``/mcp`` call or a signal from a session, at most once an hour
per process.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.feature_flags import deployment_gate_enabled
from omnigent.server.mcp_feedback import (
    PRINCIPAL_SESSION,
    TEMPLATE_MAX_CHARS,
    feedback_enabled,
    fingerprint,
    flush_dry_runs,
    sys_tool_name,
)
from omnigent.server.mcp_feedback_scrub import redact_feedback_text, scrub_text
from omnigent.stores.mcp_signal_store import (
    KIND_CALL_ERROR,
    KIND_DIGEST_DELIVERED,
    KIND_DRY_RUN_ONLY,
    KIND_FEEDBACK,
    PART_SPACE,
    SOURCE_SYS_TOOL,
    McpSignal,
    McpSignalStore,
)
from omnigent.tools.builtins.feedback import INTENT_ARG, INTENT_MAX_CHARS

_logger = logging.getLogger(__name__)

TOP_GROUPS = 10
SAMPLES_PER_GROUP = 2
RETENTION_S = 30 * 86_400
DELIVERY_INTERVAL_S = 7 * 86_400
DELIVERY_CHECK_INTERVAL_S = 3600
SPACE_NAME = "MCP Feedback"
SESSIONS_MINED = 100
ITEMS_PER_SESSION = 200
#: How long after a tool's output its failure may still be stored.
STORE_DELAY_MAX_S = 30
UNCLASSIFIED = "Unclassified: inspect the samples."

_SEVERITY_WEIGHT = {"low": 1, "medium": 3, "high": 6, "blocker": 10}
_KIND_WEIGHT = {KIND_CALL_ERROR: 1, KIND_DRY_RUN_ONLY: 2}


@dataclass(frozen=True)
class _Rule:
    rule_id: str
    matches: Callable[[McpSignal], bool]
    hint: str


def _code_in(*codes: str) -> Callable[[McpSignal], bool]:
    return lambda signal: (signal.error_code or "") in codes


def _text_matches(pattern: str) -> Callable[[McpSignal], bool]:
    compiled = re.compile(pattern, re.IGNORECASE)

    def check(signal: McpSignal) -> bool:
        text = " ".join(
            part or "" for part in (signal.error_template, signal.happened, signal.tried)
        )
        return bool(compiled.search(text))

    return check


# First match wins; keep the specific rules above the generic ones.
_RULES: tuple[_Rule, ...] = (
    _Rule(
        "dry_run_only",
        lambda signal: signal.kind == KIND_DRY_RUN_ONLY,
        "Agents stop at the dry run of {tool}: start its description with 'Nothing happens "
        "unless confirm is true' and return a 'set confirm:true to perform it' hint in "
        "the dry-run result.",
    ),
    _Rule(
        "create_session_seed_message",
        lambda signal: (
            signal.tool == "create_session"
            and ("message" in (signal.arg_keys or "").split(",") or signal.kind == KIND_FEEDBACK)
        ),
        "create_session stores message as history and starts no turn: create the session "
        "without message, then call send_message with wait:true (or make create_session "
        "dispatch the seed message).",
    ),
    _Rule(
        "auth",
        lambda signal: (
            _code_in("unauthorized", "forbidden", "http_401", "http_403")(signal)
            or _text_matches(r"\b(401|403|unauthori[sz]ed|forbidden|token (?:expired|invalid))")(
                signal
            )
        ),
        "Auth failures on {tool}: the agent token is expired, revoked or lacks the project "
        "scope. Rotate the agent-account token or widen its project allow-list.",
    ),
    _Rule(
        "rate_limited",
        _code_in("rate_limited", "bot_streak_limit", "bot_session_quota"),
        "Agents hit limits on {tool}: honor retry_after_seconds, batch calls, or raise "
        "the limit for this bot if the traffic is expected.",
    ),
    _Rule(
        "invalid_arguments",
        _code_in("invalid_arguments", "validation_error", "http_400", "http_422"),
        "Agents send arguments {tool} refuses ({template}): name the expected type and "
        "source of the parameter in its description, or accept the alias agents use.",
    ),
    _Rule(
        "not_found",
        _code_in("not_found", "http_404"),
        "{tool} gets ids it cannot find: say in the description where the id comes from "
        "(e.g. list_agents data[].id) and that ids are scoped to the caller.",
    ),
    _Rule(
        "unknown_tool",
        _code_in("unknown_tool"),
        "Agents call a tool this server does not have: look for a renamed tool or a feature "
        "that is off, and correct the name in the agent's instructions.",
    ),
    _Rule(
        "tool_not_allowed",
        _code_in("toolset_not_enabled", "read_only_mode"),
        "{tool} is outside the caller's toolsets, read-only mode or role preset: widen them "
        "if the bot needs it, or drop the tool from its instructions.",
    ),
    _Rule(
        "turn_failed",
        _code_in("turn_failed"),
        "Turns started with {tool} end failed: open the session of the last call and check "
        "its agent, model and host.",
    ),
    _Rule(
        "buffered_send",
        _text_matches(r"buffer|queued|not delivered|pending input"),
        "Messages to {tool} are buffered or not delivered: return the delivery state in "
        "the result and document when a queued message is sent.",
    ),
    _Rule(
        "timeout",
        _text_matches(r"time(?:d)? ?out|deadline"),
        "{tool} times out: document the default timeout_seconds and return partial "
        "progress, or let agents poll get_session instead of waiting.",
    ),
    _Rule(
        "internal",
        _code_in("internal"),
        "Server bug: {tool} raised an unexpected exception. Check the server log around "
        "the last-seen time and add a regression test.",
    ),
)


def _weight(signal: McpSignal) -> int:
    if signal.kind == KIND_FEEDBACK:
        return _SEVERITY_WEIGHT.get(signal.severity or "medium", 3)
    return _KIND_WEIGHT.get(signal.kind, 1)


def fix_hint(signal: McpSignal) -> tuple[str, str]:
    """``(rule_id, hint)`` for a group's first signal; ``unclassified`` when none match."""
    for rule in _RULES:
        if rule.matches(signal):
            return rule.rule_id, rule.hint.format(
                tool=signal.tool,
                template=redact_feedback_text(signal.error_template or "no message"),
            )
    return "unclassified", UNCLASSIFIED


def _safe_sample(fields: dict[str, Any]) -> dict[str, Any]:
    """Also protect stored signals and digests produced by older servers."""
    return {
        key: redact_feedback_text(value) if isinstance(value, str) else value
        for key, value in fields.items()
        if value is not None
    }


def _sample(signal: McpSignal) -> dict[str, Any]:
    fields = {
        "kind": signal.kind,
        "error_code": signal.error_code,
        "message": signal.error_template,
        "arg_keys": signal.arg_keys,
        "intent": signal.intent,
        "severity": signal.severity,
        "tried": signal.tried,
        "happened": signal.happened,
        "suggestion": signal.suggestion,
    }
    return _safe_sample(fields)


def build_digest(
    signals: Iterable[McpSignal], *, now: int, days: int, top: int = TOP_GROUPS
) -> dict[str, Any]:
    """Group *signals* by fingerprint and rank groups by weighted count.

    :param signals: Stored and mined signals; delivery markers are ignored.
    :param now: Epoch seconds the digest is for.
    :param days: Window length, echoed in the result.
    :param top: How many groups to return.
    :returns: ``{"window_days", "generated_at", "total_signals", "groups"}``; each
        group has ``tool``, ``kind``, ``source``, ``error_code``, ``count``,
        ``weight``, ``agents``, ``first_seen``, ``last_seen``, ``samples``,
        ``rule`` and ``fix_hint``.
    """
    groups: dict[str, list[McpSignal]] = {}
    total = 0
    for signal in signals:
        if signal.kind == KIND_DIGEST_DELIVERED:
            continue
        total += 1
        groups.setdefault(signal.fingerprint, []).append(signal)
    ranked = []
    for members in groups.values():
        members.sort(key=lambda signal: signal.created_at, reverse=True)
        head = members[0]
        rule_id, hint = fix_hint(head)
        agents = sorted({signal.account_id or signal.principal_kind for signal in members})
        ranked.append(
            {
                "tool": head.tool,
                "kind": head.kind,
                "source": head.source,
                "error_code": head.error_code,
                "count": len(members),
                "weight": sum(_weight(signal) for signal in members),
                "agents": agents,
                "first_seen": members[-1].created_at,
                "last_seen": head.created_at,
                "samples": [_sample(signal) for signal in members[:SAMPLES_PER_GROUP]],
                "rule": rule_id,
                "fix_hint": hint,
            }
        )
    ranked.sort(key=lambda group: (-group["weight"], -group["last_seen"], group["tool"]))
    return {
        "window_days": days,
        "generated_at": now,
        "total_signals": total,
        "groups": ranked[:top],
    }


def _call_arguments(data: Any) -> tuple[list[Any], bool]:
    """Return argument values and whether an intent could have been recorded."""
    try:
        parsed = json.loads(getattr(data, "arguments", "") or "{}")
    except (TypeError, ValueError):
        return [], False
    if not isinstance(parsed, dict):
        return [], False
    has_intent = isinstance(parsed.pop(INTENT_ARG, None), str)
    return list(parsed.values()), has_intent


def tool_error_text(output: Any) -> str | None:
    """The message of an ``{"error": ...}`` tool output, in any form a harness stores it.

    claude-sdk stores the JSON itself, claude-native the MCP text blocks around it, and
    OpenCode puts an ``[error] <type>`` line before a failure's own text; a result may
    also sit in a ``{"result": ...}`` envelope.
    """
    payload = output
    for _layer in range(4):
        if isinstance(payload, str):
            if payload.startswith("[error]"):
                payload = payload.partition("\n")[2]
            try:
                payload = json.loads(payload)
            except (ValueError, RecursionError):
                return None
        if isinstance(payload, list):
            texts = [
                block["text"]
                for block in payload
                if isinstance(block, dict) and isinstance(block.get("text"), str)
            ]
            payload = texts[0] if len(texts) == 1 else None
        elif isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                error = error.get("message")
            if isinstance(error, str):
                return error
            payload = payload["result"] if set(payload) == {"result"} else None
        else:
            return None
    return None


def _async_arguments(arguments: Iterable[Any]) -> tuple[Any, ...] | None:
    """Mask one JSON wrapper. Withhold free text for malformed or nested payloads."""
    from omnigent.server.mcp_feedback_scrub import SCRUB_INPUT_MAX_CHARS

    values: list[str] = []
    decoded = None
    remaining = SCRUB_INPUT_MAX_CHARS
    for value in arguments:
        # Only the target name and its serialized arguments are expected.
        if not isinstance(value, str) or len(values) >= 2:
            return None
        remaining -= len(value)
        if remaining < 0:
            return None
        values.append(value)
        if not value.lstrip().startswith(("{", "[")):
            continue
        if decoded is not None:
            return None
        try:
            # Keep duplicate keys and values for masking.
            decoded = json.loads(value, object_pairs_hook=list)
        except (ValueError, RecursionError):
            return None
        pending = [decoded]
        while pending:
            item = pending.pop()
            if isinstance(item, list | tuple):
                if isinstance(item, tuple) and item[0] == "args":
                    return None
                pending.extend(item)
            elif isinstance(item, str) and item.lstrip().startswith(("{", "[", '"')):
                return None
    return (*values, decoded) if decoded is not None else None


def sys_error_signal(
    *,
    tool: str,
    error: str,
    argument_values: Iterable[Any],
    owner_key: str,
    session_id: str,
    agent_id: str | None,
    created_at: int,
    intent: str | None = None,
) -> McpSignal:
    """The ``call_error`` signal of one failed in-session ``sys_*`` call.

    Mined and recorded errors both come from here, so one failure has one fingerprint.
    """
    from omnigent.runner.tool_dispatch import builtin_sys_tool_names

    if tool == "sys_call_async":
        values = _async_arguments(argument_values)
        if values is None:
            values = ()
            intent = None
            error = "error"
    else:
        values = tuple(argument_values)
    names = builtin_sys_tool_names()

    def scrub(text: str | None, limit: int) -> str | None:
        return scrub_text(text, limit, argument_values=values, known_names=names)

    template = scrub(error, TEMPLATE_MAX_CHARS)
    return McpSignal(
        kind=KIND_CALL_ERROR,
        source=SOURCE_SYS_TOOL,
        tool=tool[:64],
        principal_kind=PRINCIPAL_SESSION,
        owner_key=owner_key,
        account_id=agent_id,
        fingerprint=fingerprint(tool, "sys_error", template),
        created_at=created_at,
        error_code="sys_error",
        error_template=template,
        intent=scrub(intent, INTENT_MAX_CHARS),
        session_id=session_id,
    )


def mine_sys_tool_errors(
    conversation_store: Any, owner_key: str, since: int, *, stored: Iterable[McpSignal] = ()
) -> list[McpSignal]:
    """``call_error`` signals for ``sys_*`` tool outputs of ``{"error": ...}`` in the
    owner's sessions updated at or after *since*. Reads at most
    :data:`SESSIONS_MINED` sessions and :data:`ITEMS_PER_SESSION` items of each type.
    """
    recorded: dict[tuple[str | None, str], list[int]] = {}
    for signal in stored:
        if signal.source == SOURCE_SYS_TOOL and signal.kind == KIND_CALL_ERROR:
            recorded.setdefault((signal.session_id, signal.fingerprint), []).append(
                signal.created_at
            )
    page = conversation_store.list_conversations(
        limit=SESSIONS_MINED, kind=None, owned_by=owner_key, sort_by="updated_at"
    )
    signals: list[McpSignal] = []
    # Failures the proxy may have stored too, as (start, signal).
    with_intent: dict[tuple[str | None, str], list[tuple[int, McpSignal]]] = {}
    for conversation in page.data:
        if (getattr(conversation, "updated_at", 0) or 0) < since:
            break
        calls = conversation_store.list_items(
            conversation.id, limit=ITEMS_PER_SESSION, order="desc", type="function_call"
        )
        names = {
            item.data.call_id: (name, _call_arguments(item.data), item.created_at)
            for item in calls.data
            if (name := sys_tool_name(getattr(item.data, "name", None))) is not None
            # History lacks download status and may contain arbitrary file contents.
            and name != "sys_files_download"
        }
        if not names:
            continue
        outputs = conversation_store.list_items(
            conversation.id, limit=ITEMS_PER_SESSION, order="desc", type="function_call_output"
        )
        for item in outputs.data:
            call = names.get(getattr(item.data, "call_id", None))
            error = tool_error_text(getattr(item.data, "output", "")) if call else None
            if call is None or error is None or item.created_at < since:
                continue
            tool, (arguments, has_intent), started = call
            signal = sys_error_signal(
                tool=tool,
                error=error,
                argument_values=arguments,
                owner_key=owner_key,
                session_id=conversation.id,
                agent_id=getattr(conversation, "agent_id", None),
                created_at=item.created_at,
            )
            signals.append(signal)
            if has_intent:
                key = (signal.session_id, signal.fingerprint)
                with_intent.setdefault(key, []).append((started, signal))
    already_stored: set[int] = set()
    for key, mined in with_intent.items():
        already_stored |= _stored_twins(mined, recorded.get(key, ()))
    return [signal for signal in signals if id(signal) not in already_stored]


def _stored_twins(mined: list[tuple[int, McpSignal]], stored_at: Iterable[int]) -> set[int]:
    """The ``id()`` of each mined failure that one of the *stored_at* records describes.

    The proxy stores a failure after the call starts and shortly after its output at the
    latest; history may be written much later. Each record stands for one failure: the
    one whose time runs out first.
    """
    twins: set[int] = set()
    for stamp in sorted(stored_at):
        fitting = [
            signal
            for started, signal in mined
            if id(signal) not in twins
            and started - 1 <= stamp <= signal.created_at + STORE_DELAY_MAX_S
        ]
        if fitting:
            twins.add(id(min(fitting, key=lambda signal: signal.created_at)))
    return twins


def owner_digest(
    store: McpSignalStore,
    conversation_store: Any,
    owner_key: str,
    *,
    days: int,
    now: int | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """The digest for one owner: stored signals plus mined ``sys_*`` errors.

    :param account_id: For an agent-account caller: only its own signals, and no
        mining, since the owner's sessions may lie outside the bot's scope.
    """
    stamp = int(time.time()) if now is None else now
    since = stamp - days * 86_400
    signals = store.list_since(owner_key, since, account_id=account_id)
    if conversation_store is not None and account_id is None:
        try:
            mined = mine_sys_tool_errors(conversation_store, owner_key, since, stored=signals)
            signals.extend(mined)
        except Exception:  # mining is best effort; stored signals still count
            _logger.warning("mcp feedback: mining sys_* errors failed", exc_info=True)
    return build_digest(signals, now=stamp, days=days)


def _when(epoch: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(epoch))


def _origin(group: dict[str, Any]) -> str:
    return " · in session" if group["source"] == SOURCE_SYS_TOOL else ""


def digest_markdown(digest: dict[str, Any]) -> str:
    """Inbox body: the top groups, one line each with its fix hint."""
    lines = [
        f"{digest['total_signals']} signals in the last {digest['window_days']} days.",
        "",
    ]
    for index, group in enumerate(digest["groups"][:5], start=1):
        lines.append(
            f"{index}. **{group['tool']}** · {group['kind']}{_origin(group)}"
            f"{' · ' + group['error_code'] if group.get('error_code') else ''}"
            f" · {group['count']}× · {len(group['agents'])} agent(s)"
        )
        lines.append(f"   Fix: {group['fix_hint']}")
    if not digest["groups"]:
        lines.append("No friction recorded.")
    return "\n".join(lines)


def digest_html(digest: dict[str, Any]) -> str:
    """A static, escaped page for the Space revision."""
    escape = html.escape
    rows = []
    for group in digest["groups"]:
        samples = "".join(
            f"<li><code>{escape(json.dumps(_safe_sample(sample), ensure_ascii=False))}</code></li>"
            for sample in group["samples"]
        )
        rows.append(
            "<section>"
            f"<h2>{escape(group['tool'])} <small>{escape(group['kind'])}{_origin(group)}"
            f"{' · ' + escape(group['error_code']) if group.get('error_code') else ''}"
            f" · {group['count']}× · weight {group['weight']}</small></h2>"
            f"<p><strong>Fix:</strong> {escape(redact_feedback_text(group['fix_hint']))}</p>"
            f"<p>Agents: {escape(', '.join(group['agents']))} · first "
            f"{_when(group['first_seen'])} · last {_when(group['last_seen'])}</p>"
            f"<ul>{samples}</ul></section>"
        )
    body = "".join(rows) or "<p>No friction recorded.</p>"
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>MCP Feedback</title>"
        "<style>body{font-family:system-ui,sans-serif;margin:1.5rem;max-width:60rem}"
        "section{border-top:1px solid #8884;padding:.5rem 0}small{font-weight:normal;"
        "opacity:.7}code{white-space:pre-wrap;word-break:break-word}</style></head><body>"
        f"<h1>MCP Feedback</h1><p>{digest['total_signals']} signals in the last "
        f"{digest['window_days']} days · generated {_when(digest['generated_at'])}</p>"
        f"{body}</body></html>"
    )


@dataclass
class DeliveryTargets:
    """What a digest can be delivered to; each part is optional.

    :param space_store: Where spaces are kept, when Spaces are mounted.
    :param space_access: Space permission checker that goes with *space_store*.
    :param spaces_available: Live gate for Spaces.
    :param inbox_item_store: Inbox store, when Inbox is mounted.
    :param inbox_available: Live gate for Inbox.
    :param permission_store: Resolves an owner's account registration for Spaces.
    """

    space_store: Any = None
    space_access: Any = None
    spaces_available: Callable[[], bool] | None = None
    inbox_item_store: Any = None
    inbox_available: Callable[[], bool] | None = None
    permission_store: Any = None


def _any_target(targets: DeliveryTargets) -> bool:
    """Whether Spaces or Inbox can take a digest now; else skip the mining work."""
    if targets.space_store is not None and targets.spaces_available is not None:
        if deployment_gate_enabled(targets.spaces_available, "spaces"):
            return True
    if targets.inbox_item_store is not None and targets.inbox_available is not None:
        return deployment_gate_enabled(targets.inbox_available, "user_inbox")
    return False


def _deliver_space(
    targets: DeliveryTargets, owner_key: str, digest: dict[str, Any]
) -> bool | None:
    """Publish the digest to the owner's Space; ``None`` when Spaces are unavailable."""
    from omnigent.spaces.access import workspace_registrations
    from omnigent.spaces.service import SpaceError, SpaceService, SpaceViewer

    if targets.space_store is None or targets.space_access is None:
        return None
    if targets.spaces_available is None or not deployment_gate_enabled(
        targets.spaces_available, "spaces"
    ):
        return None
    registration = workspace_registrations(targets.permission_store, [owner_key])[owner_key]
    service = SpaceService(
        targets.space_store, targets.space_access, SpaceViewer(owner_key, registration)
    )
    space_id = None
    cursor = None
    while space_id is None:
        page = service.list_owned(limit=100, cursor=cursor)
        space_id = next(
            (item["id"] for item in page["items"] if item.get("name") == SPACE_NAME), None
        )
        cursor = page.get("next_cursor")
        if not cursor:
            break
    if space_id is None:
        space_id = service.create(SPACE_NAME)["id"]
    space = service.get(space_id)
    if space.get("share_mode") != "space" or not targets.space_access.is_private(space_id):
        return None
    revision = service.create_revision(space_id, {"html": digest_html(digest), "sdk_version": 1})
    publish: dict[str, Any] = {"revision_id": revision["id"]}
    version = space.get("version")
    if version is not None:
        publish["if_version"] = version
    try:
        service.publish(space_id, publish, require_private=True)
    except SpaceError as exc:
        if exc.code != "NOT_PRIVATE":
            raise
        return None
    return True


def _deliver_space_once(
    store: McpSignalStore,
    targets: DeliveryTargets,
    owner_key: str,
    digest: dict[str, Any],
    period: str,
) -> bool | None:
    """:func:`_deliver_space`, unless an earlier try this *period* already published.

    A pass is retried until every target succeeds; without this, each retry for a
    failing Inbox would add another revision.
    """
    if store.has_delivery(owner_key, period, PART_SPACE):
        return True
    space = _deliver_space(targets, owner_key, digest)
    if space:
        store.claim_delivery(owner_key, period, digest["generated_at"], part=PART_SPACE)
    return space


def _deliver_inbox(
    targets: DeliveryTargets,
    owner_key: str,
    digest: dict[str, Any],
    credit: tuple[str, str] | None,
) -> bool | None:
    """Post the week's Inbox card; ``None`` when Inbox or a session to credit is missing."""
    from omnigent.stores.inbox_item_store import (
        SERVER_CARD_KEY_PREFIX,
        DuplicateInboxItemError,
        NewInboxItem,
    )

    if targets.inbox_item_store is None or credit is None:
        return None
    if targets.inbox_available is None or not deployment_gate_enabled(
        targets.inbox_available, "user_inbox"
    ):
        return None
    session_id, agent_id = credit
    week = time.strftime("%G-W%V", time.gmtime(digest["generated_at"]))
    item = NewInboxItem(
        user_id=owner_key,
        source_session_id=session_id,
        agent_id=agent_id,
        kind="info",
        title=f"MCP feedback: top {min(5, len(digest['groups']))} issues this week",
        body_md=digest_markdown(digest),
        links=[],
        actions=[],
        media=[],
        primary_link=None,
        topic="mcp-feedback",
        dedupe_key=f"{SERVER_CARD_KEY_PREFIX}mcp-feedback:{week}",
    )
    try:
        targets.inbox_item_store.create(item)
    except DuplicateInboxItemError:
        return True
    return True


def _inbox_credit(conversation_store: Any, owner_key: str) -> tuple[str, str] | None:
    """The owner's most recently updated session with an agent: the card needs one."""
    if conversation_store is None:
        return None
    page = conversation_store.list_conversations(
        limit=20, kind=None, owned_by=owner_key, sort_by="updated_at"
    )
    for conversation in page.data:
        agent_id = getattr(conversation, "agent_id", None)
        if agent_id:
            return conversation.id, agent_id
    return None


def deliver_due_digests(
    store: McpSignalStore,
    conversation_store: Any,
    targets: DeliveryTargets,
    *,
    now: int | None = None,
    owners: Sequence[str] | None = None,
    enabled: Callable[[], bool] = lambda: True,
) -> list[str]:
    """Prune old rows and deliver each owner's digest when the last one is a week old.

    :param enabled: The live feature flag, read before each owner and each target;
        turning it off ends the pass.
    :returns: Owners whose digest was delivered.
    """
    stamp = int(time.time()) if now is None else now
    store.prune(stamp - RETENTION_S)
    delivered: list[str] = []
    if not _any_target(targets):
        return delivered
    for owner_key in (
        owners if owners is not None else store.owners_since(stamp - DELIVERY_INTERVAL_S)
    ):
        if not enabled():
            break
        if owner_key.startswith("agent:"):
            continue  # a bot without an owner has no Space or Inbox
        last = store.last_delivery(owner_key)
        if last is not None and stamp - last < DELIVERY_INTERVAL_S:
            continue
        digest = owner_digest(store, conversation_store, owner_key, days=7, now=stamp)
        if not digest["groups"]:
            continue
        period = time.strftime("%G-W%V", time.gmtime(stamp))
        marker_id = store.claim_delivery(owner_key, period, stamp)
        if marker_id is None:
            continue  # another process delivered this period
        if not enabled():
            store.release_delivery(marker_id)
            break
        try:
            space = _deliver_space_once(store, targets, owner_key, digest, period)
        except Exception:  # try the Inbox anyway and retry next pass
            _logger.warning("mcp feedback: Space delivery failed", exc_info=True)
            space = False
        if not enabled():
            store.release_delivery(marker_id)
            break
        try:
            inbox = _deliver_inbox(
                targets, owner_key, digest, _inbox_credit(conversation_store, owner_key)
            )
        except Exception:
            _logger.warning("mcp feedback: Inbox delivery failed", exc_info=True)
            inbox = False
        if space is False or inbox is False or not (space or inbox):
            # Retry next pass; neither target gets the same week twice.
            store.release_delivery(marker_id)
            continue
        delivered.append(owner_key)
    return delivered


def maybe_deliver_digests(app_state: Any, *, now: float | None = None) -> asyncio.Task | None:
    """Start a delivery pass in the background if an hour has passed since the last one.

    Called after an ``/mcp`` call or a signal from a session while the feature is on, so
    nothing runs while it is off and there is no timer. Returns the started task, if any.
    """
    if not feedback_enabled(app_state):
        return None
    clock = time.monotonic() if now is None else now
    last = getattr(app_state, "mcp_feedback_last_check", None)
    if last is not None and clock - last < DELIVERY_CHECK_INTERVAL_S:
        return None
    app_state.mcp_feedback_last_check = clock
    store = app_state.mcp_signal_store
    conversation_store = getattr(app_state, "mcp_feedback_conversation_store", None)
    targets = getattr(app_state, "mcp_feedback_targets", None) or DeliveryTargets()

    async def run() -> None:
        try:
            await flush_dry_runs(app_state)
            await asyncio.to_thread(
                deliver_due_digests,
                store,
                conversation_store,
                targets,
                enabled=lambda: feedback_enabled(app_state),
            )
        except Exception:  # a failed pass retries on the next check
            _logger.warning("mcp feedback: delivery pass failed", exc_info=True)

    task = asyncio.get_running_loop().create_task(run())
    pending: set[asyncio.Task] = getattr(app_state, "mcp_feedback_tasks", set())
    pending.add(task)
    task.add_done_callback(pending.discard)
    app_state.mcp_feedback_tasks = pending
    return task


def create_mcp_feedback_router(auth_provider: Any) -> APIRouter:
    """``GET /v1/mcp-feedback/digest``: the caller's digest; 404 while the feature is off."""
    from omnigent.server.routes._auth_helpers import require_user

    router = APIRouter()

    @router.get("/mcp-feedback/digest")
    async def get_digest(request: Request, days: int = 7) -> dict[str, Any]:
        state = request.app.state
        if not feedback_enabled(state):
            raise OmnigentError("Not found", code=ErrorCode.NOT_FOUND)
        if not 1 <= days <= 30:
            raise OmnigentError("days must be from 1 to 30", code=ErrorCode.INVALID_INPUT)
        user_id = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        owner = request.scope.get("mcp_owner_id")
        account = request.scope.get("mcp_account_id")
        is_bot = isinstance(owner, str) and bool(owner)
        await flush_dry_runs(state)
        return await asyncio.to_thread(
            owner_digest,
            state.mcp_signal_store,
            getattr(state, "mcp_feedback_conversation_store", None),
            owner if is_bot else user_id,
            days=days,
            # Never None for a bot, which would show it all of the owner's data.
            account_id=str(account or "unknown") if is_bot else None,
        )

    return router
