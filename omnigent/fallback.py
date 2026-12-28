"""Validated provider fallback settings (AC-1, AC-4, AC-5)."""

import logging
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt

Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Entry(Settings):
    provider: Name
    model: Annotated[str, Field(pattern=r"^\S+$")]
    # Models of one provider/connection that share credit and usage limits.
    quota_pool: Name | None = None
    # AC-16 What the target can take; an unset window is read from the model catalog.
    tools: bool = True
    context_window: PositiveInt | None = None

    def same_target(self, other: "Entry") -> bool:
        return self.provider == other.provider and self.model == other.model


class Chain(Settings):
    strict: bool = False
    entries: list[Entry]


class Pressure(Settings):
    base_s: PositiveInt = 60
    max_s: PositiveInt = 900
    honor_retry_after: bool = True


class Window(Settings):
    s: PositiveInt = 18000


class Credit(Window):
    s: PositiveInt = 86400
    probe_every_s: PositiveInt = 900


class Budget(Settings):
    until: Literal["period_end"] = "period_end"


class Cooldown(Settings):
    rate_limit: Pressure = Pressure()
    usage_limit: Window = Window()
    credit: Credit = Credit()
    budget: Budget = Budget()


#: The session label that names what a session is for, e.g. ``"review"``. Clients may set it.
PURPOSE_LABEL = "omnigent.fallback.purpose"


class Precheck(Settings):
    """Skip targets the server already knows are out of quota before a turn starts."""

    enabled: bool = True
    low_used_percent: Annotated[int, Field(ge=1, le=100)] = 95


# AC-14
class Exhausted(Settings):
    """What happens when no chain entry can take the turn."""

    attended: Literal["wait", "ask", "stop"] = "ask"
    unattended: Literal["wait", "ask", "stop"] = "wait"
    max_wait_s: PositiveInt = 21600


class Fallback(Settings):
    enabled: bool = False
    mode: Literal["observe", "enforce"] = "enforce"
    max_switches_per_turn: NonNegativeInt = 2
    # AC-12 Shared by every request, retry and switch of one turn.
    max_attempts_per_turn: PositiveInt = 6
    retry_window_s: PositiveInt = 300
    cross_harness: Literal["never", "subagents", "always"] = "subagents"
    deny_providers: list[Name] = []
    cooldown: Cooldown = Cooldown()
    chains: dict[Name, Chain | list[Entry]] = {}
    purposes: dict[Name, Name] = {}
    provider_allowlist: dict[Name, list[Name]] = {}
    budgets: dict[Name, object] = {}
    precheck: Precheck = Precheck()
    exhausted: Exhausted = Exhausted()


# AC-4
def parse_fallback(raw: object, catalog: dict[str, set[str]]) -> Fallback:
    settings = Fallback.model_validate(raw)
    if set(settings.purposes.values()) - settings.chains.keys():
        raise ValueError("Unknown fallback purpose chain")
    if settings.budgets or settings.cross_harness != "subagents":
        logging.getLogger(__name__).warning(
            "Fallback budgets and cross_harness have no effect: a session only switches "
            "within its harness family"
        )
    pressure = settings.cooldown.rate_limit
    if pressure.base_s > pressure.max_s:
        raise ValueError("Invalid rate limit cooldown range")
    for name, chain in settings.chains.items():
        entries = chain if isinstance(chain, list) else chain.entries
        valid = []
        for entry in entries:
            if entry.provider in settings.deny_providers:
                raise ValueError("Denied provider in fallback chain")
            models = catalog.get(entry.provider)
            if models is None or (models and entry.model not in models):
                logging.getLogger(__name__).warning(
                    "Skipping unknown target in fallback chain %s", name
                )
                continue
            valid.append(entry)
        entries[:] = valid
    return settings


class AcpBinding(Entry):
    command: str
    session_id_mode: str
    send_model: bool
    env_passthrough: list[str]


class EffortCap(Settings):
    """One model's effort ceiling, as ``routing.effort_caps`` spells it."""

    fallback: str | None = None
    unsupported: list[str] = []


class TurnPlan(Settings):
    primary: str
    model: str
    quota_pool: str | None = None
    chain_id: str
    cooldown: Cooldown
    switches: NonNegativeInt
    # Every bound target. Without a directive only the first ``default`` are used.
    alternatives: list[Entry]
    default: NonNegativeInt | None = None
    # Chains a server directive may select (AC-6, AC-7).
    chains: dict[str, Chain] = {}
    # AC-16 An allowlist is resolved by the server; never switch without its answer.
    needs_directive: bool = False
    max_attempts: PositiveInt = 6
    retry_window_s: PositiveInt = 300
    # Bare model id -> cap; ``None`` keeps the built-in caps.
    effort_caps: dict[str, EffortCap] | None = None


class AcpPlan(TurnPlan):
    bindings: list[AcpBinding]


# AC-6, AC-7, AC-16, AC-17
class TurnDirective(BaseModel):
    """What the server decided for one turn of one session.

    Unknown keys are ignored, so an older executor accepts a newer server's directive.
    """

    model_config = ConfigDict(extra="ignore")

    switch: bool = True
    chain_id: str | None = None
    strict: bool = False
    # The session's own target is not in its strict chain and must not be used.
    outside: bool = False
    # Providers the session may switch to; ``None`` means any.
    providers: list[str] | None = None


# AC-5, AC-9
def configure_acp_fallback(
    config: dict[str, object], env: dict[str, str], provider: str, model: str | None
) -> None:
    raw = config.get("fallback")
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return
    settings = Fallback.model_validate(raw)
    if provider in settings.deny_providers:
        raise ValueError("ACP provider denied by fallback configuration")
    if settings.mode != "enforce":
        return
    from omnigent.onboarding.acp_auth import resolve_acp_agent

    # AC-1 Only install a plan after resolving an eligible alternative.
    alternatives = []
    chain_id, entries = candidates(settings, provider, model)
    default = 0
    for position, entry in enumerate(
        [*entries, *extra_targets(settings, provider, model, entries)]
    ):
        agent = resolve_acp_agent(entry.provider, config)
        if not agent or (not agent.send_model and agent.model != entry.model):
            continue
        if (
            agent.omnigent_mcp != (env.get("HARNESS_ACP_OMNIGENT_MCP") == "1")
            or not agent.inject_system_prompt
        ):
            continue
        alternatives.append(
            AcpBinding(
                provider=entry.provider,
                model=entry.model,
                quota_pool=entry.quota_pool,
                command=agent.command,
                session_id_mode=agent.session_id_mode,
                send_model=agent.send_model,
                env_passthrough=list(agent.env_passthrough),
                tools=entry.tools,
                context_window=target_window(entry),
            )
        )
        default += position < len(entries)
    if not alternatives:
        return
    env["HARNESS_ACP_FALLBACK_ENABLED"] = "1"
    env["HARNESS_ACP_FALLBACK_PLAN"] = AcpPlan(
        primary=provider,
        chain_id=chain_id,
        cooldown=settings.cooldown,
        switches=settings.max_switches_per_turn,
        max_attempts=settings.max_attempts_per_turn,
        retry_window_s=settings.retry_window_s,
        default=default,
        chains=plan_chains(settings, provider),
        needs_directive=bool(settings.provider_allowlist),
        model=model or provider,
        quota_pool=primary_pool(settings, provider, model),
        bindings=alternatives,
        alternatives=[
            Entry.model_validate(item.model_dump(include=set(Entry.model_fields)))
            for item in alternatives
        ],
    ).model_dump_json()


# AC-4, AC-5
def candidates(settings: Fallback, provider: str, model: str | None) -> tuple[str, list[Entry]]:
    if not settings.max_switches_per_turn:
        return "", []
    chains = [
        chain if isinstance(chain, list) else chain.entries for chain in settings.chains.values()
    ]
    matches = [
        (name, chain[index + 1 :])
        for name, chain in zip(settings.chains, chains, strict=True)
        for index, entry in enumerate(chain)
        if entry.provider == provider and (not model or entry.model == model)
    ]
    if len(matches) != 1:
        if matches:
            logging.getLogger(__name__).warning(
                "Ambiguous fallback chain for %s; switching disabled", provider
            )
        return "", []
    name, tail = matches[0]
    alternatives: list[Entry] = []
    seen = {provider}
    for entry in tail:
        if entry.provider in seen or entry.provider in settings.deny_providers:
            continue
        seen.add(entry.provider)
        alternatives.append(entry)
    return name, alternatives


def chain_entries(settings: Fallback) -> dict[str, list[Entry]]:
    return {
        name: chain if isinstance(chain, list) else chain.entries
        for name, chain in settings.chains.items()
    }


def primary_pool(settings: Fallback, provider: str, model: str | None) -> str | None:
    """Return the quota pool a chain declares for this provider and model, if any."""
    for chain in chain_entries(settings).values():
        for entry in chain:
            if entry.provider == provider and (not model or entry.model == model):
                if entry.quota_pool:
                    return entry.quota_pool
    return None


def plan_chains(settings: Fallback, provider: str) -> dict[str, Chain]:
    """The chains a session on *provider* may be told to use, by id."""
    purposes = set(settings.purposes.values())
    return {
        name: chain if isinstance(chain, Chain) else Chain(entries=chain)
        for name, chain in settings.chains.items()
        if name in purposes
        or (isinstance(chain, Chain) and chain.strict)
        or any(entry.provider == provider for entry in chain_entries(settings)[name])
    }


def extra_targets(
    settings: Fallback, provider: str, model: str | None, known: list[Entry]
) -> list[Entry]:
    """Targets of :func:`plan_chains` besides *known* and the primary itself, each once."""
    extra: list[Entry] = []
    for chain in plan_chains(settings, provider).values():
        for entry in chain.entries:
            if entry.provider in settings.deny_providers or (
                entry.provider == provider and (not model or entry.model == model)
            ):
                continue
            if not any(entry.same_target(seen) for seen in [*known, *extra]):
                extra.append(entry)
    return extra


# AC-16
def target_window(entry: Entry) -> int | None:
    """The entry's context window: as configured, else as the model catalog reports it."""
    if entry.context_window is not None:
        return entry.context_window
    from omnigent.llms.context_window import find_model_context_window

    try:
        return find_model_context_window(entry.model)
    except Exception:  # noqa: BLE001 an unknown window never blocks a target
        return None
