"""Agent feedback loop for ``POST /mcp``: what agents tried, what broke, what to fix.

Behind :attr:`Feature.MCP_FEEDBACK`. With it on, ``/mcp`` records failed and
rate-limited calls, write-tool dry runs never confirmed within
:data:`DRY_RUN_CONFIRM_WINDOW_S`, and ``send_feedback`` reports in
``mcp_tool_signals``; every tool accepts an optional ``intent``; and
``feedback_digest`` summarizes the owner's signals. Rows keep declared argument
names only, and text is redacted and capped before it is stored. In-session agents
report through :mod:`omnigent.server.session_tool_feedback`.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from omnigent.server.feature_flags import Feature, deployment_gate_enabled
from omnigent.server.mcp_feedback_scrub import scrub_text
from omnigent.server.mcp_tool_meta import annotate_tools
from omnigent.stores.mcp_signal_store import (
    KIND_CALL_ERROR,
    KIND_DRY_RUN_ONLY,
    KIND_FEEDBACK,
    SOURCE_MCP_HTTP,
    McpSignal,
    McpSignalStore,
)
from omnigent.tools.builtins.feedback import (
    FEEDBACK_PER_DAY,
    FEEDBACK_TEXT_MAX_CHARS,
    INTENT_ARG,
    INTENT_MAX_CHARS,
    SEVERITIES,
    feedback_schema,
    schema_with_intent,
)

_logger = logging.getLogger(__name__)

TEMPLATE_MAX_CHARS = 300
ARG_KEYS_MAX_CHARS = 300
DRY_RUN_CONFIRM_WINDOW_S = 600
MAX_PENDING_DRY_RUNS = 1000
ERROR_ROW_INTERVAL_S = 60
PRINCIPAL_SESSION = "session"
MAX_THROTTLE_KEYS = 5000
SEND_FEEDBACK = "send_feedback"
FEEDBACK_DIGEST = "feedback_digest"

_SESSION_ID = re.compile(r"^(?:[0-9a-fA-F]{32}|[0-9a-fA-F-]{36})$")
UNKNOWN_TOOL = "<unknown_tool>"
UNKNOWN_ARG = "<unknown>"
# How harnesses store the name of an Omnigent MCP tool: Claude, Hermes, OpenCode.
_MCP_TOOL_PREFIXES = ("mcp__omnigent__", "mcp_omnigent_", "omnigent_")
_EXPIRED_KEY = ("", "", "")


def feedback_enabled(app_state: Any) -> bool:
    """Whether the feature is on and a signal store is configured, failing closed."""
    if getattr(app_state, "mcp_signal_store", None) is None:
        return False
    flags = getattr(app_state, "feature_flags", None)
    enabled = getattr(flags, "enabled", None)
    if enabled is None:
        return False
    return deployment_gate_enabled(lambda: enabled(Feature.MCP_FEEDBACK), "mcp_feedback")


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


def sys_tool_name(name: Any) -> str | None:
    """The bare name when *name* is an in-session ``sys_*`` tool Omnigent ships, else ``None``.

    Sessions store the bare name (claude-sdk) or one with a prefix of
    :data:`_MCP_TOOL_PREFIXES`. The first call imports the runner's tool list, so call it
    off the loop.
    """
    from omnigent.runner.tool_dispatch import builtin_sys_tool_names

    if not isinstance(name, str):
        return None
    bare = without_mcp_prefix(name)
    return bare if bare in builtin_sys_tool_names() else None


def without_mcp_prefix(name: str) -> str:
    for prefix in _MCP_TOOL_PREFIXES:
        if name.startswith(prefix):
            return name.removeprefix(prefix)
    return name


def fingerprint(*parts: str | None) -> str:
    """Stable group key for a digest, e.g. ``(tool, error_code, template)``."""
    joined = "\x1f".join(part or "" for part in parts)
    return hashlib.sha1(joined.encode("utf-8"), usedforsecurity=False).hexdigest()


def valid_intent(intent: Any) -> bool:
    """Whether the optional intent meets the tool schema's type and length limits."""
    return intent is None or (isinstance(intent, str) and len(intent) <= INTENT_MAX_CHARS)


def with_intent(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies of *tools* whose input schemas also declare the optional ``intent``."""
    result = []
    for tool in tools:
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict):
            result.append(tool)
            continue
        result.append({**tool, "inputSchema": schema_with_intent(schema)})
    return result


def feedback_tool_definitions() -> list[dict[str, Any]]:
    """``send_feedback`` and ``feedback_digest``, advertised while the feature is on."""
    report = feedback_schema()
    report["properties"]["session_id"] = {
        "type": "string",
        "description": "Session it is about; dropped if you cannot read it.",
    }
    tools: list[dict[str, Any]] = [
        {
            "name": SEND_FEEDBACK,
            "description": (
                "Report friction with an Omnigent tool so it gets fixed: unclear parameters, "
                "surprising defaults, errors. Writes at once, without confirm. Leave out "
                f"secrets and personal data. At most {FEEDBACK_PER_DAY} a day."
            ),
            "inputSchema": report,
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
    """Who made a call, filled in server-side.

    :param principal_kind: ``"agent_account"``, ``"user"``, or ``"session"`` for an
        in-session agent.
    :param owner_key: The human the signal belongs to: the owner of the bot or the
        session, or the user.
    :param account_id: Agent account id for a bot, the agent's id for a session, else
        ``None``.
    """

    principal_kind: str
    owner_key: str
    account_id: str | None


class DryRunTracker:
    """Write-tool dry runs, each waiting for a ``confirm:true`` call to the same tool.

    Best effort, in memory per process: a restart drops pending entries, and with
    several server processes a dry run and its confirm on different processes still
    yield a signal. Past :data:`MAX_PENDING_DRY_RUNS` the oldest is written early.
    """

    def __init__(self, window_s: int = DRY_RUN_CONFIRM_WINDOW_S) -> None:
        self._window_s = window_s
        self._pending: deque[tuple[tuple[str, str, str], McpSignal]] = deque()  # oldest first
        self._lock = threading.Lock()

    def note(self, caller: SignalCaller, tool: str, signal: McpSignal) -> None:
        """Remember an unconfirmed dry run; a repeated one keeps its own 10 minutes."""
        with self._lock:
            self._pending.append((_dry_run_key(caller, tool), signal))

    def confirm(self, caller: SignalCaller, tool: str, now: int) -> None:
        """A confirmed call clears that caller's dry runs of the tool within the window."""
        confirmed = _dry_run_key(caller, tool)
        with self._lock:
            self._pending = deque(
                (key, signal)
                for key, signal in self._pending
                if key != confirmed or now - signal.created_at >= self._window_s
            )

    def expired(self, now: int) -> list[McpSignal]:
        """Pop dry runs older than the window, plus the oldest beyond the size cap."""
        out: list[McpSignal] = []
        with self._lock:
            while self._pending:
                _key, signal = self._pending[0]
                over_cap = len(self._pending) > MAX_PENDING_DRY_RUNS
                if not over_cap and now - signal.created_at < self._window_s:
                    break
                self._pending.popleft()
                out.append(signal)
        return out

    def put_back(self, signals: Iterable[McpSignal]) -> None:
        """Return popped dry runs that could not be stored; a confirm no longer clears them.

        While storing keeps failing, the size cap drops the ones returned last.
        """
        with self._lock:
            room = max(0, MAX_PENDING_DRY_RUNS - len(self._pending))
            returned = [(_EXPIRED_KEY, signal) for signal in signals][:room]
            self._pending.extendleft(reversed(returned))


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


async def flush_dry_runs(app_state: Any, *, now: int | None = None) -> None:
    """Store the dry runs whose time to confirm has passed, so a digest includes them.

    Never raises for a failed insert: it ends the pass, and the rest waits for the next
    one, with the failed row last so that it cannot hold up the others.
    """
    stamp = int(time.time()) if now is None else now
    tracker = dry_run_tracker(app_state)
    waiting = deque(tracker.expired(stamp))
    try:
        while waiting:
            await asyncio.to_thread(app_state.mcp_signal_store.record, waiting[0])
            waiting.popleft()
    except asyncio.CancelledError:
        waiting.popleft()  # its insert goes on in the thread
        raise
    except Exception:
        _logger.warning("mcp feedback: storing a dry run failed", exc_info=True)
        waiting.rotate(-1)
    finally:
        tracker.put_back(waiting)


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
    known_names: Collection[str] = frozenset(),
    read_only: bool = False,
    now: int | None = None,
) -> None:
    """Record what one ``tools/call`` says about friction. Never raises.

    A failed call writes a ``call_error`` row; a successful write-tool dry run
    waits in the tracker; a ``confirm:true`` call within the window clears it.
    Expired dry runs are written as ``dry_run_only`` rows on every pass.

    :param declared_args: The tool's declared argument names; ``None`` for a tool
        the server does not declare, whose agent-chosen name is not stored.
    :param known_names: Public tool and argument names an error message may keep.
    :param read_only: Whether the call can never write, e.g. the ``list`` action of a
        hidden alias that also declares ``confirm``; it is then no dry run.
    """
    try:
        store: McpSignalStore = app_state.mcp_signal_store
        stamp = int(time.time()) if now is None else now
        tracker = dry_run_tracker(app_state)
        await flush_dry_runs(app_state, now=stamp)
        write_tool = not read_only and declared_args is not None and "confirm" in declared_args
        if write_tool and confirm:
            tracker.confirm(caller, tool, stamp)
        # The caller chose these words, so an error message may not carry them either.
        chosen_names = [key for key in args if not _known_name(key, declared_args)]
        if declared_args is None:
            chosen_names.append(tool)
        tool = safe_tool_name(tool, declared_args)
        # Early refusals may still carry an unvalidated intent in the original arguments.
        if not valid_intent(intent):
            intent = None
        values = [value for key, value in args.items() if key != INTENT_ARG]
        values.extend(chosen_names)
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
            intent=scrub_text(
                intent, INTENT_MAX_CHARS, argument_values=values, known_names=known_names
            ),
            session_id=_session_arg(args),
        )
        if outcome == "error":
            template = scrub_text(
                error_message,
                TEMPLATE_MAX_CHARS,
                argument_values=values,
                known_names=known_names,
            )
            group = fingerprint(tool, error_code, template)
            if write_throttle(app_state).allow(
                (caller.owner_key, caller.account_id, group), stamp
            ):
                row = replace(
                    base,
                    error_code=(error_code or "error")[:64],
                    error_template=template,
                    fingerprint=group,
                )
                await asyncio.to_thread(store.record, row)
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
            await flush_dry_runs(app_state, now=stamp)  # the oldest, if over the cap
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
    session_readable: bool = False,
    known_tools: frozenset[str],
    now: int | None = None,
    source: str = SOURCE_MCP_HTTP,
    session_id: str | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """Store one ``feedback`` row and return ``{id, recorded}``.

    :param intent: The call's optional ``intent``, already validated.
    :param session_readable: Whether the caller may read ``args["session_id"]``;
        an unreadable session id is dropped, not refused.
    :param source: Where the report came from; the digest groups each source apart.
    :param session_id: The session the server knows the report came from; it replaces
        ``args["session_id"]``.
    :param known_tools: Tool names the caller has; ``tool`` is stored only if it is one of
        them or a ``sys_*`` tool that sessions have, else as ``general``.
    :raises ToolFailure: ``invalid_arguments`` on missing or oversized fields,
        ``rate_limited`` past :data:`FEEDBACK_PER_DAY`.
    """
    from omnigent.server.mcp_endpoint import ToolFailure

    requested_tool = _required_text(args, "tool").strip()
    raw_tool = without_mcp_prefix(requested_tool)
    tool = (
        raw_tool
        if requested_tool == "general" or raw_tool in known_tools
        else await asyncio.to_thread(sys_tool_name, raw_tool)
    )
    unknown = (args["tool"], raw_tool) if tool is None else None
    tool = tool or "general"

    def scrub_report(text: Any, limit: int = FEEDBACK_TEXT_MAX_CHARS) -> str | None:
        return scrub_text(text, limit, argument_values=unknown)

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
    signal_id = ""
    if operation_id and session_id:
        import uuid

        signal_id = uuid.uuid5(
            uuid.NAMESPACE_URL, f"omnigent:feedback:{session_id}:{operation_id}"
        ).hex
    signal = McpSignal(
        id=signal_id,
        kind=KIND_FEEDBACK,
        source=source,
        tool=tool,
        principal_kind=caller.principal_kind,
        owner_key=caller.owner_key,
        account_id=caller.account_id,
        fingerprint=fingerprint(
            tool, KIND_FEEDBACK, None if source == SOURCE_MCP_HTTP else source
        ),
        created_at=stamp,
        intent=scrub_report(intent, INTENT_MAX_CHARS),
        severity=severity,
        tried=scrub_report(tried),
        happened=scrub_report(happened),
        suggestion=scrub_report(suggestion),
        session_id=session_id or (_session_arg(args) if session_readable else None),
    )
    receipt = await asyncio.to_thread(store.record_feedback, signal, FEEDBACK_PER_DAY)
    if receipt is None:
        raise ToolFailure(
            f"feedback limit reached ({FEEDBACK_PER_DAY} a day)",
            code="rate_limited",
            http_status=429,
            retry_after_seconds=3600,
        )
    return {"id": receipt, "recorded": True}


def digest_days(args: Mapping[str, Any]) -> int:
    """``days`` from ``feedback_digest`` arguments, 1–30, default 7."""
    from omnigent.server.mcp_endpoint import ToolFailure

    days = args.get("days", 7)
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 30:
        raise ToolFailure("days must be an integer from 1 to 30", code="invalid_arguments")
    return days
