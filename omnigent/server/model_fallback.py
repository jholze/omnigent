"""Per-session failover decisions of the server (AC-6 to AC-8, AC-14, AC-16, AC-17).

The executor walks a chain; this module decides which chain a session belongs to,
whether it may leave its model, and how a turn ends once the chain is exhausted.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.fallback import (
    PURPOSE_LABEL,
    Chain,
    Entry,
    Fallback,
    TurnDirective,
    candidates,
    chain_entries,
)
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
)

if TYPE_CHECKING:
    from omnigent.entities.conversation import Conversation
    from omnigent.server.model_availability import ProviderMonitor, Target

_logger = logging.getLogger(__name__)

#: Server-owned: the chain the session was routed on, and whether it is strict.
CHAIN_LABEL = "omnigent.fallback.chain"
STRICT_LABEL = "omnigent.fallback.strict"
#: Server-owned: the model routing pinned, so a later manual pick is told apart.
ROUTED_MODEL_LABEL = "omnigent.fallback.routed_model"
#: Server-owned: a pending resume, ``"<task id>|<resume at>|<waiting since>"``.
WAIT_LABEL = "omnigent.fallback.wait"
SERVER_LABELS = frozenset({CHAIN_LABEL, STRICT_LABEL, ROUTED_MODEL_LABEL, WAIT_LABEL})

EndState = Literal["wait", "ask", "stop"]


def _monitor() -> ProviderMonitor | None:
    from omnigent.runtime import get_caps

    return get_caps().provider_monitor


# AC-6, AC-7
@dataclass(frozen=True)
class SessionChain:
    """The chain a session is bound to. ``entries`` is empty when the config lost it."""

    chain_id: str
    strict: bool
    entries: tuple[Entry, ...]

    def lists(self, model: str | None, provider: str | None = None) -> bool:
        """Whether the chain has this target; an unknown part matches any entry."""
        return (model is not None or provider is not None) and any(
            model in (None, entry.model) and provider in (None, entry.provider)
            for entry in self.entries
        )

    def labels(self) -> dict[str, str]:
        return {CHAIN_LABEL: self.chain_id, STRICT_LABEL: "true" if self.strict else "false"}


def _chain(settings: Fallback, chain_id: str, *, strict: bool = False) -> SessionChain:
    configured = settings.chains.get(chain_id)
    return SessionChain(
        chain_id,
        strict or (isinstance(configured, Chain) and configured.strict),
        tuple(chain_entries(settings).get(chain_id, ())),
    )


def session_chain(
    settings: Fallback, labels: Mapping[str, str], model: str | None = None
) -> SessionChain | None:
    """The persisted chain, or the one the session's purpose names.

    A chain recorded without a purpose came from routing; it no longer applies once
    the session runs a model the chain does not list. A strict chain always applies.
    """
    purpose = labels.get(PURPOSE_LABEL)
    chain_id = labels.get(CHAIN_LABEL) or settings.purposes.get(purpose or "")
    if not chain_id:
        return None
    chain = _chain(settings, chain_id, strict=labels.get(STRICT_LABEL) == "true")
    if not chain.strict and not purpose and model is not None and not chain.lists(model):
        return None
    return chain


def routed_chain(
    settings: Fallback, model: str, provider: str | None = None
) -> SessionChain | None:
    """The only chain that lists a routed pick; ``None`` when none or several do."""
    matches = [
        chain
        for chain in (_chain(settings, name) for name in settings.chains)
        if chain.lists(model, provider)
    ]
    return matches[0] if len(matches) == 1 else None


# AC-8
def chain_models(labels: Mapping[str, str]) -> frozenset[str] | None:
    """The models routing may offer a session with a chain; ``None`` leaves them all."""
    monitor = _monitor()
    if monitor is None or monitor.settings.mode != "enforce":
        return None
    chain = session_chain(monitor.settings, labels)
    return frozenset(entry.model for entry in chain.entries) if chain else None


# AC-7
def routed_labels(labels: Mapping[str, str], model: str) -> dict[str, str]:
    """What routing records with a model it pins: the model and the chain it belongs to."""
    monitor = _monitor()
    if monitor is None:
        return {}
    chain = session_chain(monitor.settings, labels) if labels.get(PURPOSE_LABEL) else None
    chain = chain or routed_chain(monitor.settings, model)
    return {ROUTED_MODEL_LABEL: model} | (chain.labels() if chain else {})


# AC-6, AC-7
def creation_labels(labels: Mapping[str, str], routed_model: str | None) -> dict[str, str]:
    """The server-owned labels of a new session; empty while fallback is disabled.

    :param routed_model: The model the server chose for it, ``None`` when it chose none.
    """
    monitor = _monitor()
    if monitor is None:
        return {}
    if routed_model is not None:
        return routed_labels(labels, routed_model)
    chain = session_chain(monitor.settings, labels)
    return chain.labels() if chain else {}


# AC-6
def strict_creation_model(labels: Mapping[str, str], harness: str) -> str | None:
    """The first model of the session's strict chain *harness* can start on, if it has one.

    :raises OmnigentError: 400 when the harness can run no model of the chain.
    """
    monitor = _monitor()
    if monitor is None or monitor.settings.mode != "enforce":
        return None
    chain = session_chain(monitor.settings, labels)
    if chain is None or not chain.strict:
        return None
    from omnigent.runner.subagent_routing import harness_family, model_in_family

    family = harness_family(harness)
    fitting = next(
        (entry.model for entry in chain.entries if model_in_family(family, entry.model)), None
    )
    if fitting is None:
        raise OmnigentError(
            f"The strict fallback chain {chain.chain_id!r} has no model for harness {harness!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    return fitting


def require_strict_model(labels: Mapping[str, str], model: str) -> None:
    """Refuse a model that the session's strict chain does not list."""
    monitor = _monitor()
    if monitor is None or monitor.settings.mode != "enforce":
        return
    chain = session_chain(monitor.settings, labels)
    if chain is not None and chain.strict and not chain.lists(model):
        raise OmnigentError(
            f"Model {model!r} is not in the strict fallback chain {chain.chain_id!r} "
            "of this session",
            code=ErrorCode.INVALID_INPUT,
        )


# AC-17
def manually_pinned(conv: Conversation, model: str | None, parent: Conversation | None) -> bool:
    """Whether a person or an orchestrator chose *model*, rather than routing."""
    if model is None:
        return False
    if conv.labels.get(ROUTED_MODEL_LABEL) == model:
        return False
    # A child that inherited its parent's routed model was not pinned either.
    return parent is None or parent.labels.get(ROUTED_MODEL_LABEL) != model


# AC-16
def allowed_providers(
    settings: Fallback, project_id: str | None, agent: str | None
) -> list[str] | None:
    """The allowlists of the project and the agent combined; ``None`` when neither has one."""
    lists = [
        set(settings.provider_allowlist[key])
        for key in (project_id, agent)
        if key and key in settings.provider_allowlist
    ]
    return sorted(set.intersection(*lists)) if lists else None


def turn_directive(
    monitor: ProviderMonitor,
    conv: Conversation,
    *,
    model: str | None,
    routed: bool,
    pinned: str | None = None,
    provider: str | None = None,
    parent: Conversation | None = None,
    agent: str | None = None,
) -> TurnDirective | None:
    """What the executor may do this turn; ``None`` in observe mode, which changes nothing.

    :param model: The model this turn runs, or ``None`` when it is not known.
    :param pinned: The model the session or message names, ``None`` for the agent's default.
    :param routed: Whether routing chose *model* for this very turn.
    """
    settings = monitor.settings
    if settings.mode != "enforce":
        return None
    override = conv.model_fallback_override
    chain = session_chain(settings, conv.labels, model)
    return TurnDirective(
        switch=override == "on"
        or (override != "off" and (routed or not manually_pinned(conv, pinned, parent))),
        chain_id=chain.chain_id if chain else None,
        strict=chain.strict if chain else False,
        outside=bool(chain and chain.strict and not chain.lists(model, provider)),
        providers=allowed_providers(settings, conv.project_id, agent or conv.sub_agent_name),
    )


# AC-6, AC-8
def following_entries(
    settings: Fallback, directive: TurnDirective, model: str | None, provider: str | None
) -> list[Entry]:
    """The entries of the directive's chain this turn may move to, in order."""
    entries = chain_entries(settings).get(directive.chain_id or "", [])
    start = next(
        (
            index
            for index, entry in enumerate(entries)
            if entry.model == model and provider in (None, entry.provider)
        ),
        None,
    )
    if start is None and not directive.strict:
        return []
    return [
        entry
        for entry in entries[0 if start is None else start + 1 :]
        if entry.provider not in settings.deny_providers
        and (directive.providers is None or entry.provider in directive.providers)
    ]


# AC-3
def wanted_targets(
    monitor: ProviderMonitor,
    tenant: str,
    directive: TurnDirective,
    model: str | None,
    provider: str | None,
) -> list[Target]:
    """The targets the turn may use, in order: its own first, then the rest of its chain."""
    settings = monitor.settings
    own = [
        target
        for target in monitor.targets(tenant)
        if target.model == model and provider in (None, target.provider)
    ][:1]
    if not directive.switch:
        return own
    if directive.chain_id is not None:
        rest = following_entries(settings, directive, model, provider)
    else:
        rest = candidates(settings, own[0].provider, model)[1] if own else []
    targets = (monitor.target(tenant, entry.provider, entry.model) for entry in rest)
    return ([] if directive.outside else own) + [t for t in targets if t is not None]


# AC-14
@dataclass(frozen=True)
class PendingResume:
    """A turn that waits for a provider, stored on the session that failed."""

    task_id: str
    resume_at: int
    since: int

    @classmethod
    def read(cls, labels: Mapping[str, str]) -> PendingResume | None:
        parts = (labels.get(WAIT_LABEL) or "").split("|")
        if len(parts) != 3 or not (parts[1].isdigit() and parts[2].isdigit()):
            return None
        return cls(parts[0], int(parts[1]), int(parts[2]))

    def label(self) -> dict[str, str]:
        return {WAIT_LABEL: f"{self.task_id}|{self.resume_at}|{self.since}"}


def unattended(conv: Conversation) -> bool:
    """Whether nobody is expected to answer: a sub-agent or an automation's session."""
    return conv.parent_conversation_id is not None or any(
        conv.labels.get(key)
        for key in (SCHEDULED_TASK_ORIGIN_LABEL_KEY, SCHEDULED_TASK_RUN_LABEL_KEY)
    )


def end_state(
    monitor: ProviderMonitor, conv: Conversation, tenant: str, target: str, now: float
) -> tuple[EndState, int | None]:
    """How the turn ends, and when it resumes for ``"wait"`` (epoch seconds, whole minute)."""
    settings = monitor.settings.exhausted
    away = unattended(conv)
    action = settings.unattended if away else settings.attended
    if action != "wait":
        return action, None
    give_up: EndState = "stop" if away else "ask"
    provider, _, model = target.partition("/")
    available = [monitor.available_at(tenant, provider, model, now)]
    directive = turn_directive(
        monitor, conv, model=model, pinned=conv.model_override, routed=False
    )
    if directive is not None and directive.switch:
        chain = session_chain(monitor.settings, conv.labels, model) or routed_chain(
            monitor.settings, model, provider
        )
        available += [
            monitor.available_at(tenant, entry.provider, entry.model, now)
            for entry in (chain.entries if chain else ())
            if directive.providers is None or entry.provider in directive.providers
        ]
    known = [at for at in available if at is not None]
    if not known:
        return give_up, None
    pending = PendingResume.read(conv.labels)
    since = pending.since if pending is not None else now
    # The scheduler works in whole minutes; leave it time to pick the task up.
    resume_at = math.ceil((max(min(known), now) + 30) / 60) * 60
    if resume_at > since + settings.max_wait_s:
        return give_up, None
    return "wait", resume_at


def resume_message(conv: Conversation, target: str) -> str:
    """What the resumed session is told. It continues the work and never replays the turn."""
    if conv.parent_conversation_id is None:
        return (
            f"The provider of {target} should be available again. Continue the task where it "
            "stopped. Check what is already done first and do not repeat it."
        )
    return (
        f"The sub-agent session {conv.id} ({conv.title or conv.sub_agent_name or 'sub-agent'}) "
        f"stopped because {target} was not available. It should be available again. If its work "
        "is still needed, tell it to continue where it stopped."
    )


class ResumeScheduler:
    """Stores a resume as a one-time scheduled task, so it survives a server restart."""

    def __init__(
        self,
        store: Any,
        on_created: Callable[[Any], None],
        on_cancelled: Callable[[str], None],
    ) -> None:
        """
        :param store: The scheduled task store.
        :param on_created: Tells the running scheduler about a new task.
        :param on_cancelled: Tells it that a task id is gone.
        """
        self._store = store
        self._on_created = on_created
        self._on_cancelled = on_cancelled

    def schedule(self, session: Conversation, owner: str | None, when: int, message: str) -> str:
        """Create the task that sends *message* into *session* at *when*; return its id."""
        from omnigent.tools.builtins.scheduled_tasks import (
            reminder_name,
            reminder_prompt,
            reminder_rrule,
        )

        if session.agent_id is None:
            raise ValueError("the session has no agent to continue with")
        at = datetime.fromtimestamp(when, UTC)
        title = "Provider available again"
        name = reminder_name(message, title)
        task = self._store.create(
            self._store.allocate_scheduled_task_id(user_id=owner, name=name),
            name=name,
            prompt=reminder_prompt(message, at, title),
            rrule=reminder_rrule(at),
            user_id=owner,
            agent_id=session.agent_id,
            timezone="UTC",
            session_mode="continue",
            session_id=session.id,
            host_id=session.host_id,
            kind="reminder",
        )
        self._on_created(task)
        return str(task.id)

    def cancel(self, task_id: str) -> None:
        self._on_cancelled(task_id)
        self._store.delete(task_id)


def settle(
    monitor: ProviderMonitor,
    store: Any,
    conv: Conversation,
    owner: str | None,
    tenant: str,
    target: str,
    now: float | None = None,
) -> dict[str, str]:
    """End an exhausted turn: ``{"end_state": …}``, plus ``resume_at`` when it waits."""
    now = time.time() if now is None else now
    state, resume_at = end_state(monitor, conv, tenant, target, now)
    if state == "wait" and resume_at is not None:
        pending = PendingResume.read(conv.labels)
        session = (
            conv
            if conv.parent_conversation_id is None
            else store.get_conversation(conv.root_conversation_id)
        )
        try:
            if monitor.resumes is None or session is None:
                raise RuntimeError("scheduled tasks are not available")
            if pending is not None and pending.resume_at > now:
                # One turn can report its end twice; the first resume stands.
                resume_at = pending.resume_at
            else:
                task_id = monitor.resumes.schedule(
                    session, owner, resume_at, resume_message(conv, target)
                )
                since = pending.since if pending is not None else int(now)
                store.set_labels(conv.id, PendingResume(task_id, resume_at, since).label())
            return {
                "end_state": "wait",
                "resume_at": datetime.fromtimestamp(resume_at, UTC).isoformat(),
            }
        except Exception:
            _logger.warning("Could not schedule a resume for session=%s", conv.id, exc_info=True)
            state = "stop" if unattended(conv) else "ask"
    return {"end_state": state}


def drop_pending_resume(
    monitor: ProviderMonitor, store: Any, conv: Conversation, now: float, *, done: bool = False
) -> None:
    """Forget a wait that a new message overtook, or that ended with a finished turn."""
    pending = PendingResume.read(conv.labels)
    if pending is None:
        return
    if pending.resume_at > now and monitor.resumes is not None:
        monitor.resumes.cancel(pending.task_id)
    elif not done:
        # The resume itself: keep ``since`` so repeated waits stay within the maximum.
        return
    store.set_labels(conv.id, {WAIT_LABEL: ""})
    conv.labels.pop(WAIT_LABEL, None)
