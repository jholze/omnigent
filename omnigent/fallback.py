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


# AC-4
def parse_fallback(raw: object, catalog: dict[str, set[str]]) -> Fallback:
    settings = Fallback.model_validate(raw)
    if set(settings.purposes.values()) - settings.chains.keys():
        raise ValueError("Unknown fallback purpose chain")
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
