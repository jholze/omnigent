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


class Precheck(Settings):
    """Skip targets the server already knows are out of quota before a turn starts."""

    enabled: bool = True
    low_used_percent: Annotated[int, Field(ge=1, le=100)] = 95


class Fallback(Settings):
    enabled: bool = False
    mode: Literal["observe", "enforce"] = "enforce"
    max_switches_per_turn: NonNegativeInt = 2
    cross_harness: Literal["never", "subagents", "always"] = "subagents"
    deny_providers: list[Name] = []
    cooldown: Cooldown = Cooldown()
    chains: dict[Name, Chain | list[Entry]] = {}
    purposes: dict[Name, Name] = {}
    provider_allowlist: dict[Name, list[Name]] = {}
    budgets: dict[Name, object] = {}
    precheck: Precheck = Precheck()


# AC-4
def parse_fallback(raw: object, catalog: dict[str, set[str]]) -> Fallback:
    settings = Fallback.model_validate(raw)
    if set(settings.purposes.values()) - settings.chains.keys():
        raise ValueError("Unknown fallback purpose chain")
    if (
        settings.budgets
        or settings.provider_allowlist
        or settings.purposes
        or settings.cross_harness != "subagents"
        or any(isinstance(chain, Chain) and chain.strict for chain in settings.chains.values())
    ):
        logging.getLogger(__name__).warning(
            "Fallback budgets, provider_allowlist, purposes, cross_harness and strict "
            "routing are unsupported. provider_allowlist disables switching"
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
    alternatives: list[Entry]
    # Bare model id -> cap; ``None`` keeps the built-in caps.
    effort_caps: dict[str, EffortCap] | None = None


class AcpPlan(TurnPlan):
    bindings: list[AcpBinding]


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
    for entry in entries:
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
            )
        )
    if not alternatives:
        return
    env["HARNESS_ACP_FALLBACK_ENABLED"] = "1"
    env["HARNESS_ACP_FALLBACK_PLAN"] = AcpPlan(
        primary=provider,
        chain_id=chain_id,
        cooldown=settings.cooldown,
        switches=settings.max_switches_per_turn,
        model=model or provider,
        quota_pool=primary_pool(settings, provider, model),
        bindings=alternatives,
        alternatives=[
            Entry(provider=item.provider, model=item.model, quota_pool=item.quota_pool)
            for item in alternatives
        ],
    ).model_dump_json()


# AC-4, AC-5
def candidates(settings: Fallback, provider: str, model: str | None) -> tuple[str, list[Entry]]:
    if not settings.max_switches_per_turn or settings.provider_allowlist:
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
