"""Per-session failover decisions of the server (AC-6 to AC-8, AC-14, AC-16, AC-17).

The executor walks a chain; this module decides which chain a session belongs to,
whether it may leave its model, and how a turn ends once the chain is exhausted.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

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
    FALLBACK_WAIT_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
)

if TYPE_CHECKING:
    from omnigent.entities.conversation import Conversation
    from omnigent.server.model_availability import ProviderMonitor, Target
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)

#: Server-owned: the chain the session was routed on, and whether it is strict.
CHAIN_LABEL = "omnigent.fallback.chain"
STRICT_LABEL = "omnigent.fallback.strict"
#: Server-owned: the model routing pinned, so a later manual pick is told apart.
ROUTED_MODEL_LABEL = "omnigent.fallback.routed_model"
#: Server-owned: the model a turn runs on when nobody names one, ``"<configured>|<reported>"``.
#: Empty while only turns with a named model have reported one. A third field ``send`` means
#: that the harness process may be on another model, so a turn must name this one.
DEFAULT_MODEL_LABEL = "omnigent.fallback.default_model"
#: Server-owned: a pending resume, ``"<task id>|<resume at>|<waiting since>"``.
WAIT_LABEL = FALLBACK_WAIT_LABEL_KEY
SERVER_LABELS = frozenset(
    {CHAIN_LABEL, STRICT_LABEL, ROUTED_MODEL_LABEL, DEFAULT_MODEL_LABEL, WAIT_LABEL}
)

EndState = Literal["wait", "ask", "stop"]


def _monitor() -> ProviderMonitor | None:
    from omnigent.runtime import get_caps

    return get_caps().provider_monitor


# AC-3, FR-021
def default_model(
    monitor: ProviderMonitor, conv: Conversation, configured: str | None
) -> tuple[str | None, bool]:
    """``(model, certain)`` a turn of *conv* runs on when nobody names a model.

    The harness reports the model behind an alias or an unnamed default. A report counts as
    certain once a turn without a named model made it: one from a pinned, routed or switched
    turn names another model.

    :param configured: The model the agent or its provider configures, if any.
    """
    in_chains = {target.model for target in monitor.targets("")}
    if configured in in_chains:
        return configured, True
    label = conv.labels.get(DEFAULT_MODEL_LABEL)
    if label is None:
        learned, certain = conv.reported_model, False
    else:
        named, learned, _ = _label_fields(label)
        learned, certain = (learned if named == (configured or "") else None), True
    if learned and (configured is None or learned in in_chains):
        return learned, certain
    return configured, True


def _label_fields(label: str) -> tuple[str, str, bool]:
    """``(configured, reported, send)`` of a default model label."""
    configured, _, rest = label.partition("|")
    reported, _, send = rest.partition("|")
    return configured, reported, send == "send"


def default_model_label(
    configured: str | None, reported: str, known: str | None = None
) -> dict[str, str]:
    """The label that stores what a turn without a named model ran on.

    :param known: The label so far; the mark that the model must be sent is kept.
    """
    send = "|send" if known and _label_fields(known)[2] else ""
    return {DEFAULT_MODEL_LABEL: f"{configured or ''}|{reported}{send}"}


def left_default_label(
    known: str | None, configured: str | None, running: str | None
) -> dict[str, str]:
    """What to store when a turn leaves the session's default model; empty for no change.

    A harness process keeps the last model it was given, so an agent that configures none
    returns to its default only if later turns name it.

    :param running: The default the turn leaves, ``None`` when it was not on it.
    """
    if not known and running is not None and running != configured:
        return {
            DEFAULT_MODEL_LABEL: f"{configured or ''}|{running}{'' if configured else '|send'}"
        }
    if known:
        named, reported, send = _label_fields(known)
        if not named and reported and not send:
            return {DEFAULT_MODEL_LABEL: f"|{reported}|send"}
    return {}


def default_to_send(labels: Mapping[str, str], configured: str | None) -> str | None:
    """The default model a turn must name because the harness process may be on another."""
    named, reported, send = _label_fields(labels.get(DEFAULT_MODEL_LABEL) or "")
    return reported if send and not named and configured is None else None


# AC-6, AC-7
@dataclass(frozen=True)
class SessionChain:
    """The chain a session is bound to. ``entries`` is empty when the config lost it."""

    chain_id: str
    strict: bool
    entries: tuple[Entry, ...]

    def lists(self, model: str | None, provider: str | None = None) -> bool:
        """Whether the chain has this target; an unknown part matches any entry.

        Spellings of one model match, such as ``claude-opus-4-8[1m]`` and ``claude-opus-4-8``.
        """
        from omnigent.server.smart_routing import _bare_id

        bare = _bare_id(model) if model is not None else None
        return (model is not None or provider is not None) and any(
            bare in (None, _bare_id(entry.model)) and provider in (None, entry.provider)
            for entry in self.entries
        )

    def labels(self) -> dict[str, str]:
        return {CHAIN_LABEL: self.chain_id, STRICT_LABEL: "true" if self.strict else "false"}

    def refusal(self) -> str:
        return (
            f"The strict fallback chain {self.chain_id!r} of this session has no model that "
            "this session can use. Choose a model from the chain, or use a session on one of "
            "its providers."
        )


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
class ChainModels(NamedTuple):
    """What a session's chain leaves routing to choose from."""

    models: frozenset[str]
    #: Routing must decline rather than offer a model the chain does not list.
    strict: bool


def chain_models(labels: Mapping[str, str]) -> ChainModels | None:
    """The models routing may offer a session with a chain; ``None`` leaves them all."""
    monitor = _monitor()
    if monitor is None or monitor.settings.mode != "enforce":
        return None
    chain = session_chain(monitor.settings, labels)
    if chain is None:
        return None
    return ChainModels(frozenset(entry.model for entry in chain.entries), chain.strict)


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
def strict_creation_model(
    labels: Mapping[str, str], harness: str, provider: Callable[[], str | None] | None = None
) -> str | None:
    """The first model of the session's strict chain *harness* can start on, if it has one.

    :param provider: Looks up the provider the session runs on; asked for a strict chain only.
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
    runs_on = provider() if provider is not None else None
    fitting = next(
        (
            entry.model
            for entry in chain.entries
            if model_in_family(family, entry.model) and runs_on in (None, entry.provider)
        ),
        None,
    )
    if fitting is None:
        on = f" on provider {runs_on!r}" if runs_on else ""
        raise OmnigentError(
            f"The strict fallback chain {chain.chain_id!r} has no model for harness "
            f"{harness!r}{on}",
            code=ErrorCode.INVALID_INPUT,
        )
    return fitting


def strict_refusal(
    labels: Mapping[str, str], model: str | None, provider: str | None = None
) -> str | None:
    """Why a session may not run *model* on *provider*: its strict chain does not list it."""
    monitor = _monitor()
    if monitor is None or monitor.settings.mode != "enforce":
        return None
    chain = session_chain(monitor.settings, labels)
    outside = chain and chain.strict and not (model and chain.lists(model, provider))
    return chain.refusal() if chain and outside else None


def strict_fork_model(
    labels: Mapping[str, str],
    picked: str | None,
    inherited: str | None,
    harness: str | None,
    provider: Callable[[], str | None] | None = None,
) -> str | None:
    """The chain model a fork of a strict session has to start on instead of *inherited*.

    :raises OmnigentError: 400 when *picked* or every chain model is unusable.
    """
    if picked is not None:
        require_strict_model(labels, picked)
        return None
    if strict_refusal(labels, inherited) is None:
        return None
    return strict_creation_model(labels, harness or "", provider)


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
def allowed_providers(settings: Fallback, *names: str | None) -> list[str] | None:
    """The allowlists of a project, agent and sub-agent combined; ``None`` when none has one."""
    lists = [
        set(settings.provider_allowlist[name])
        for name in names
        if name and name in settings.provider_allowlist
    ]
    return sorted(set.intersection(*lists)) if lists else None


def _agent_name(conv: Conversation) -> str | None:
    """The name of the session's agent, for turns whose sender does not name it. Blocking."""
    from omnigent.runtime import get_agent_store

    agent = get_agent_store().get(conv.agent_id) if conv.agent_id else None
    return agent.name if agent is not None else None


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
    :param agent: The agent's name, looked up when an allowlist needs it.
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
        # A strict chain never trusts a model nobody named, whatever its provider.
        outside=bool(chain and chain.strict and not (model and chain.lists(model, provider))),
        providers=(
            allowed_providers(
                settings, conv.project_id, agent or _agent_name(conv), conv.sub_agent_name
            )
            if settings.provider_allowlist
            else None
        ),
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
            if not directive.outside
            and entry.model == model
            and provider in (None, entry.provider)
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


def next_entries(
    settings: Fallback,
    directive: TurnDirective,
    model: str | None,
    provider: str | None,
    *,
    runs_on: str | None = None,
) -> tuple[str, list[Entry]]:
    """``(chain id, entries)`` a turn on this target may move to, in order.

    :param runs_on: The provider of a session that can change only its model. A strict
        chain then leaves it the entries of that provider.
    """
    if directive.chain_id is None:
        chain_id, entries = candidates(settings, provider or "", model)
    else:
        chain_id = directive.chain_id
        # Entering a strict chain is no switch, so the switch limit does not apply.
        entries = (
            following_entries(settings, directive, model, provider)
            if settings.max_switches_per_turn or directive.outside
            else []
        )
    return chain_id, [
        entry
        for entry in entries
        if (directive.providers is None or entry.provider in directive.providers)
        and (not directive.strict or runs_on in (None, entry.provider))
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
    if directive.chain_id is None and own:
        provider = own[0].provider
    rest = next_entries(settings, directive, model, provider)[1]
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
    monitor: ProviderMonitor,
    conv: Conversation,
    tenant: str,
    usable: Sequence[str],
    now: float,
) -> tuple[EndState, int | None]:
    """How the turn ends, and when it resumes for ``"wait"`` (epoch seconds, whole minute).

    :param usable: The ``"provider/model"`` targets this very session can run on. Any other
        entry of its chain may be healthy, but waiting for it would only repeat the failure.
    """
    settings = monitor.settings.exhausted
    away = unattended(conv)
    action = settings.unattended if away else settings.attended
    if action != "wait":
        return action, None
    otherwise: EndState = "stop" if away else "ask"
    available = (
        monitor.available_at(tenant, provider, model, now)
        for provider, _, model in (name.partition("/") for name in usable)
    )
    known = [at for at in available if at is not None]
    if not known:
        return otherwise, None
    pending = PendingResume.read(conv.labels)
    since = pending.since if pending is not None else now
    # The scheduler works in whole minutes; leave it time to pick the task up.
    resume_at = math.ceil((max(min(known), now) + 30) / 60) * 60
    if resume_at > since + settings.max_wait_s:
        return otherwise, None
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
        store: ScheduledTaskStore,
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


def give_up(conv: Conversation) -> dict[str, str]:
    """The end of a turn that waiting cannot help, such as an unusable strict chain."""
    return {"end_state": "stop" if unattended(conv) else "ask"}


def settle(
    monitor: ProviderMonitor,
    store: ConversationStore,
    conv: Conversation,
    owner: str | None,
    tenant: str,
    target: str,
    now: float | None = None,
    usable: Sequence[str] | None = None,
) -> dict[str, str]:
    """End an exhausted turn: ``{"end_state": …}``, plus ``resume_at`` when it waits.

    :param usable: See :func:`end_state`; without it only *target* itself is waited for.
    """
    now = time.time() if now is None else now
    provider, _, model = target.partition("/")
    chain = session_chain(monitor.settings, conv.labels, model)
    if chain is not None and chain.strict and not chain.lists(model, provider):
        # A strict chain never returns to a target it does not list.
        usable = [name for name in usable or () if name != target]
    state, resume_at = end_state(
        monitor, conv, tenant, [target] if usable is None else usable, now
    )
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
            return give_up(conv)
    return {"end_state": state}


def drop_pending_resume(
    monitor: ProviderMonitor,
    store: ConversationStore,
    conv: Conversation,
    now: float,
    *,
    done: bool = False,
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
