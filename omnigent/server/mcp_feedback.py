"""Agent feedback loop for ``POST /mcp``: what agents tried, what broke, what to fix.

Behind :attr:`Feature.MCP_FEEDBACK`. With it on, ``/mcp`` records failed and
rate-limited calls, write-tool dry runs never confirmed within
:data:`DRY_RUN_CONFIRM_WINDOW_S`, and ``send_feedback`` reports in
``mcp_tool_signals``; every tool accepts an optional ``intent``; and
``feedback_digest`` summarizes the owner's signals. Rows keep declared argument
names only, and text is redacted and capped before it is stored.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import quote

from omnigent.process_logging import redact_log_text
from omnigent.server.feature_flags import Feature, deployment_gate_enabled
from omnigent.server.mcp_tool_meta import annotate_tools
from omnigent.stores.mcp_signal_store import (
    KIND_CALL_ERROR,
    KIND_DRY_RUN_ONLY,
    KIND_FEEDBACK,
    SOURCE_MCP_HTTP,
    McpSignal,
    McpSignalStore,
)

_logger = logging.getLogger(__name__)

INTENT_ARG = "intent"
INTENT_MAX_CHARS = 200
TEMPLATE_MAX_CHARS = 300
ARG_KEYS_MAX_CHARS = 300
FEEDBACK_TEXT_MAX_CHARS = 2000
FEEDBACK_PER_DAY = 20
DRY_RUN_CONFIRM_WINDOW_S = 600
MAX_PENDING_DRY_RUNS = 1000
ERROR_ROW_INTERVAL_S = 60
MAX_THROTTLE_KEYS = 5000
SEVERITIES = ("low", "medium", "high", "blocker")
SEND_FEEDBACK = "send_feedback"
FEEDBACK_DIGEST = "feedback_digest"

_INTENT_PROPERTY = {
    "type": "string",
    "maxLength": INTENT_MAX_CHARS,
    "description": "Optional: why you call this, in one line.",
}

# Normalizers run after the shared secret redaction; order matters (URLs before paths).
_OGC_TOKEN = re.compile(r"\bogc_[A-Za-z0-9_-]+")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_URL = re.compile(r"\bhttps?://[^\s\"'<>]+")
_UUID = re.compile(
    r"\b[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}\b"
)
_HEX_ID = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_PREFIXED_ID = re.compile(r"\b(?:conv|sess|call|resp|msg|item|run|task)_[A-Za-z0-9]{6,}\b")
_ABS_PATH = re.compile(r"(?<![\w.:/])(?:~|/)(?:[\w.@+-]+/)+[\w.@+-]*")
_LONG_NUMBER = re.compile(r"\b\d{5,}\b")
_WHITESPACE = re.compile(r"\s+")
# Only for error messages: they may quote an argument value back.
_QUOTED = re.compile(r"'[^'\n]{1,200}'|\"[^\"\n]{1,200}\"|`[^`\n]{1,200}`")
_WINDOWS_PATH = re.compile(r"\b[A-Za-z]:\\[^\s\"']+")
_RELATIVE_PATH = re.compile(r"(?<![\w<])(?:\.{1,2}/|[\w.-]+/)[\w./-]*[\w-]")
SYS_TOOL = re.compile(r"^sys_[a-z][a-z_]{1,59}$")
_SESSION_ID = re.compile(r"^(?:[0-9a-fA-F]{32}|[0-9a-fA-F-]{36})$")
UNKNOWN_TOOL = "<unknown_tool>"
UNKNOWN_ARG = "<unknown>"


def feedback_enabled(app_state: Any) -> bool:
    """Whether the feature is on and a signal store is configured, failing closed."""
    if getattr(app_state, "mcp_signal_store", None) is None:
        return False
    flags = getattr(app_state, "feature_flags", None)
    enabled = getattr(flags, "enabled", None)
    if enabled is None:
        return False
    return deployment_gate_enabled(lambda: enabled(Feature.MCP_FEEDBACK), "mcp_feedback")


def scrub_text(
    value: Any, max_chars: int, *, argument_values: Iterable[Any] | None = None
) -> str | None:
    """Redact secrets, replace ids, emails, URLs, paths and long numbers, and cap length.

    :param value: Free text from an agent or an error message; non-strings give ``None``.
    :param max_chars: Length cap after normalizing, e.g. ``300``.
    :param argument_values: For an error message: the call's argument values. Each one,
        and every quoted or relative-path fragment, becomes ``<value>``/``<path>``.
    :returns: The scrubbed text, or ``None`` when nothing is left.
    """
    if not isinstance(value, str):
        return None
    text = value
    if argument_values is not None:
        echoed = _strings(argument_values)
        # A route path in the message holds the value percent-encoded.
        echoed |= {quote(argument, safe="") for argument in echoed}
        for argument in sorted(echoed, key=len, reverse=True):
            text = text.replace(argument, "<value>")
        text = _QUOTED.sub("<value>", text)
        text = _WINDOWS_PATH.sub("<path>", text)
        text = _RELATIVE_PATH.sub("<path>", text)
    text = redact_log_text(text, include_whitespace_credentials=True)
    text = _OGC_TOKEN.sub("<token>", text)
    text = _EMAIL.sub("<email>", text)
    text = _URL.sub(_scrub_url, text)
    text = _UUID.sub("<id>", text)
    text = _PREFIXED_ID.sub("<id>", text)
    text = _HEX_ID.sub("<id>", text)
    text = _ABS_PATH.sub("<path>", text)
    text = _LONG_NUMBER.sub("<n>", text)
    text = _WHITESPACE.sub(" ", text).strip()
    if not text:
        return None
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"


def _strings(values: Iterable[Any]) -> set[str]:
    """String leaves of argument values that are long enough to recognize in a message."""
    found: set[str] = set()
    for value in values:
        if isinstance(value, str) and len(value) >= 3:
            found.add(value)
        elif isinstance(value, Mapping):
            found |= _strings(value.values())
        elif isinstance(value, list | tuple):
            found |= _strings(value)
    return found


def _scrub_url(match: re.Match[str]) -> str:
    # Keep scheme, host and path shape; queries and fragments often carry tokens.
    url = match.group(0).split("?", 1)[0].split("#", 1)[0]
    return _UUID.sub("<id>", url)


def argument_names(args: Mapping[str, Any], declared: frozenset[str] | None = None) -> str | None:
    """Sorted argument names without values or ``intent``, capped.

    :param declared: The tool's declared names; any other key (agent-chosen text)
        is stored as ``<unknown>``, every key when ``None``.
    """
    names = sorted(
        {
            str(key) if _known_name(str(key), declared) else UNKNOWN_ARG
            for key in args
            if key != INTENT_ARG
        }
    )
    joined = ",".join(names)
    if not joined:
        return None
    return joined[:ARG_KEYS_MAX_CHARS]


def _known_name(name: str, declared: frozenset[str] | None) -> bool:
    return declared is not None and name in declared


def safe_tool_name(name: str, declared: frozenset[str] | None) -> str:
    """*name* when the server declares that tool, else ``<unknown_tool>``."""
    return name[:64] if declared is not None else UNKNOWN_TOOL


def fingerprint(*parts: str | None) -> str:
    """Stable group key for a digest, e.g. ``(tool, error_code, template)``."""
    joined = "\x1f".join(part or "" for part in parts)
    return hashlib.sha1(joined.encode("utf-8"), usedforsecurity=False).hexdigest()


def with_intent(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies of *tools* whose input schemas also declare the optional ``intent``."""
    result = []
    for tool in tools:
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict):
            result.append(tool)
            continue
        updated = dict(tool)
        updated_schema = copy.deepcopy(schema)
        properties = updated_schema.setdefault("properties", {})
        properties.setdefault(INTENT_ARG, dict(_INTENT_PROPERTY))
        updated["inputSchema"] = updated_schema
        result.append(updated)
    return result


def feedback_tool_definitions() -> list[dict[str, Any]]:
    """``send_feedback`` and ``feedback_digest``, advertised while the feature is on."""
    text = {"type": "string", "maxLength": FEEDBACK_TEXT_MAX_CHARS}
    tools: list[dict[str, Any]] = [
        {
            "name": SEND_FEEDBACK,
            "description": (
                "Report friction with an Omnigent tool so it gets fixed: unclear parameters, "
                "surprising defaults, errors. Writes at once, without confirm. Leave out "
                f"secrets and personal data. At most {FEEDBACK_PER_DAY} a day."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tool": {
                        "type": "string",
                        "maxLength": 64,
                        "description": "Tool name, or general.",
                    },
                    "tried": {**text, "description": "What you were trying to do."},
                    "happened": {**text, "description": "What actually happened."},
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "suggestion": {**text, "description": "What would fix it."},
                    "session_id": {
                        "type": "string",
                        "description": "Session it is about; dropped if you cannot read it.",
                    },
                },
                "required": ["tool", "tried", "happened"],
                "additionalProperties": False,
            },
        },
        {
            "name": FEEDBACK_DIGEST,
            "description": (
                "Top MCP friction, grouped and ranked with fix hints: failed calls, dry runs "
                "never confirmed, and feedback. A bot sees its own calls. Read-only."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "minimum": 1, "maximum": 30},
                },
                "additionalProperties": False,
            },
        },
    ]
    return annotate_tools(tools)


@dataclass(frozen=True)
class SignalCaller:
    """Who made an ``/mcp`` call, filled in server-side.

    :param principal_kind: ``"agent_account"`` or ``"user"``.
    :param owner_key: The human the signal belongs to: the bot's owner, or the user.
    :param account_id: Agent account id for a bot, else ``None``.
    """

    principal_kind: str
    owner_key: str
    account_id: str | None


@dataclass(frozen=True)
class _PendingDryRun:
    at: int
    signal: McpSignal


class DryRunTracker:
    """Write-tool dry runs waiting for a ``confirm:true`` call to the same tool.

    Best effort, in memory per process: a restart drops pending entries, and with
    several server processes a dry run and its confirm on different processes still
    yield a signal. Past :data:`MAX_PENDING_DRY_RUNS` the oldest is written early.
    """

    def __init__(self, window_s: int = DRY_RUN_CONFIRM_WINDOW_S) -> None:
        self._window_s = window_s
        self._pending: OrderedDict[tuple[str, str, str], _PendingDryRun] = OrderedDict()
        self._lock = threading.Lock()

    def note(self, caller: SignalCaller, tool: str, signal: McpSignal) -> None:
        """Remember an unconfirmed dry run, replacing an older one for the same tool."""
        key = _dry_run_key(caller, tool)
        with self._lock:
            self._pending.pop(key, None)
            self._pending[key] = _PendingDryRun(signal.created_at, signal)

    def confirm(self, caller: SignalCaller, tool: str, now: int) -> None:
        """A confirmed call within the window clears that caller's pending dry run."""
        key = _dry_run_key(caller, tool)
        with self._lock:
            pending = self._pending.get(key)
            if pending is not None and now - pending.at < self._window_s:
                self._pending.pop(key)

    def expired(self, now: int) -> list[McpSignal]:
        """Pop dry runs older than the window, plus the oldest beyond the size cap."""
        out: list[McpSignal] = []
        with self._lock:
            while self._pending:
                key, pending = next(iter(self._pending.items()))
                over_cap = len(self._pending) > MAX_PENDING_DRY_RUNS
                if not over_cap and now - pending.at < self._window_s:
                    break
                self._pending.pop(key)
                out.append(pending.signal)
        return out


class WriteThrottle:
    """At most one stored error row per caller and error group per interval.

    A flood of identical failures (a rate-limited loop, a bot retrying bad
    arguments) then costs one insert a minute, not one per request.
    """

    def __init__(self, interval_s: int = ERROR_ROW_INTERVAL_S) -> None:
        self._interval_s = interval_s
        self._last: OrderedDict[tuple[str, str | None, str], int] = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: tuple[str, str | None, str], now: int) -> bool:
        """Whether a row for *key* may be written at *now*; records the write if so."""
        with self._lock:
            last = self._last.get(key)
            if last is not None and now - last < self._interval_s:
                return False
            self._last.pop(key, None)
            self._last[key] = now
            while len(self._last) > MAX_THROTTLE_KEYS:
                self._last.popitem(last=False)
            return True


def write_throttle(app_state: Any) -> WriteThrottle:
    """The app's error-row throttle, created on first use."""
    throttle = getattr(app_state, "mcp_feedback_throttle", None)
    if throttle is None:
        throttle = WriteThrottle()
        app_state.mcp_feedback_throttle = throttle
    return throttle


def _dry_run_key(caller: SignalCaller, tool: str) -> tuple[str, str, str]:
    return (caller.owner_key, caller.account_id or caller.principal_kind, tool)


def dry_run_tracker(app_state: Any) -> DryRunTracker:
    """The app's tracker, created on first use."""
    tracker = getattr(app_state, "mcp_dry_run_tracker", None)
    if tracker is None:
        tracker = DryRunTracker()
        app_state.mcp_dry_run_tracker = tracker
    return tracker


async def observe_call(
    app_state: Any,
    caller: SignalCaller,
    *,
    tool: str,
    args: Mapping[str, Any],
    intent: Any,
    outcome: str,
    error_code: str | None,
    error_message: str | None,
    confirm: bool,
    declared_args: frozenset[str] | None,
    read_only: bool = False,
    now: int | None = None,
) -> None:
    """Record what one ``tools/call`` says about friction. Never raises.

    A failed call writes a ``call_error`` row; a successful write-tool dry run
    waits in the tracker; any ``confirm:true`` call clears it. Expired dry runs
    are written as ``dry_run_only`` rows on every pass.

    :param declared_args: The tool's declared argument names; ``None`` for a tool
        the server does not declare, whose agent-chosen name is not stored.
    :param read_only: Whether the call can never write, e.g. the ``list`` action of a
        hidden alias that also declares ``confirm``; it is then no dry run.
    """
    try:
        store: McpSignalStore = app_state.mcp_signal_store
        stamp = int(time.time()) if now is None else now
        tracker = dry_run_tracker(app_state)
        write_tool = not read_only and declared_args is not None and "confirm" in declared_args
        if write_tool and confirm:
            tracker.confirm(caller, tool, stamp)
        rows: list[McpSignal] = []
        # The caller chose these words, so an error message may not carry them either.
        chosen_names = [key for key in args if not _known_name(key, declared_args)]
        if declared_args is None:
            chosen_names.append(tool)
        tool = safe_tool_name(tool, declared_args)
        base = McpSignal(
            kind=KIND_CALL_ERROR,
            source=SOURCE_MCP_HTTP,
            tool=tool,
            principal_kind=caller.principal_kind,
            owner_key=caller.owner_key,
            account_id=caller.account_id,
            fingerprint="",
            created_at=stamp,
            arg_keys=argument_names(args, declared_args),
            intent=scrub_text(intent, INTENT_MAX_CHARS),
            session_id=_session_arg(args),
        )
        if outcome == "error":
            values = [*args.values(), *chosen_names]
            template = scrub_text(error_message, TEMPLATE_MAX_CHARS, argument_values=values)
            group = fingerprint(tool, error_code, template)
            if write_throttle(app_state).allow(
                (caller.owner_key, caller.account_id, group), stamp
            ):
                rows.append(
                    replace(
                        base,
                        error_code=(error_code or "error")[:64],
                        error_template=template,
                        fingerprint=group,
                    )
                )
        elif write_tool and not confirm:
            tracker.note(
                caller,
                tool,
                replace(
                    base,
                    kind=KIND_DRY_RUN_ONLY,
                    error_code="dry_run_only",
                    fingerprint=fingerprint(tool, "dry_run_only", None),
                ),
            )
        rows.extend(tracker.expired(stamp))
        for row in rows:
            await asyncio.to_thread(store.record, row)
    except Exception:  # a signal must never change the tool result
        _logger.warning("mcp feedback: recording a signal failed", exc_info=True)


def _session_arg(args: Mapping[str, Any]) -> str | None:
    """``session_id`` only when it has the shape of a session id."""
    value = args.get("session_id")
    if isinstance(value, str) and _SESSION_ID.match(value):
        return value
    return None


def _required_text(args: Mapping[str, Any], name: str) -> str:
    from omnigent.server.mcp_endpoint import ToolFailure

    value = args.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ToolFailure(f"{name} is required", code="invalid_arguments")
    if len(value) > FEEDBACK_TEXT_MAX_CHARS:
        raise ToolFailure(
            f"{name} is longer than {FEEDBACK_TEXT_MAX_CHARS} characters",
            code="invalid_arguments",
        )
    return value


async def send_feedback(
    app_state: Any,
    caller: SignalCaller,
    args: Mapping[str, Any],
    *,
    intent: Any = None,
    session_readable: bool,
    known_tools: frozenset[str],
    now: int | None = None,
) -> dict[str, Any]:
    """Store one ``feedback`` row and return ``{id, recorded}``.

    :param intent: The call's optional ``intent``, already validated.
    :param session_readable: Whether the caller may read ``args["session_id"]``;
        an unreadable session id is dropped, not refused.
    :param known_tools: ``/mcp`` tool names; ``tool`` is stored only if it is one of
        them or an in-session ``sys_*`` name, else as ``general``.
    :raises ToolFailure: ``invalid_arguments`` on missing or oversized fields,
        ``rate_limited`` past :data:`FEEDBACK_PER_DAY`.
    """
    from omnigent.server.mcp_endpoint import ToolFailure

    raw_tool = _required_text(args, "tool").strip()
    known = raw_tool in known_tools or bool(SYS_TOOL.match(raw_tool))
    tool = raw_tool if known else "general"
    tried = _required_text(args, "tried")
    happened = _required_text(args, "happened")
    suggestion = args.get("suggestion")
    if suggestion is not None:
        suggestion = _required_text(args, "suggestion")
    severity = args.get("severity", "medium")
    if severity not in SEVERITIES:
        raise ToolFailure(
            f"severity must be one of {', '.join(SEVERITIES)}", code="invalid_arguments"
        )
    store: McpSignalStore = app_state.mcp_signal_store
    stamp = int(time.time()) if now is None else now
    sent_today = await asyncio.to_thread(
        store.count_feedback_since,
        caller.principal_kind,
        caller.owner_key,
        caller.account_id,
        stamp - 86_400,
    )
    if sent_today >= FEEDBACK_PER_DAY:
        raise ToolFailure(
            f"feedback limit reached ({FEEDBACK_PER_DAY} a day)",
            code="rate_limited",
            http_status=429,
            retry_after_seconds=3600,
        )
    signal = McpSignal(
        kind=KIND_FEEDBACK,
        source=SOURCE_MCP_HTTP,
        tool=tool,
        principal_kind=caller.principal_kind,
        owner_key=caller.owner_key,
        account_id=caller.account_id,
        fingerprint=fingerprint(tool, KIND_FEEDBACK, None),
        created_at=stamp,
        intent=scrub_text(intent, INTENT_MAX_CHARS),
        severity=severity,
        tried=scrub_text(tried, FEEDBACK_TEXT_MAX_CHARS),
        happened=scrub_text(happened, FEEDBACK_TEXT_MAX_CHARS),
        suggestion=scrub_text(suggestion, FEEDBACK_TEXT_MAX_CHARS),
        session_id=_session_arg(args) if session_readable else None,
    )
    signal_id = await asyncio.to_thread(store.record, signal)
    return {"id": signal_id, "recorded": True}


def digest_days(args: Mapping[str, Any]) -> int:
    """``days`` from ``feedback_digest`` arguments, 1–30, default 7."""
    from omnigent.server.mcp_endpoint import ToolFailure

    days = args.get("days", 7)
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 30:
        raise ToolFailure("days must be an integer from 1 to 30", code="invalid_arguments")
    return days
