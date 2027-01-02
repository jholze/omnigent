"""Pure parsing of team-chat mention tokens.

A mention is a token ``<@kind:target>`` with one of three kinds —
``user`` (a principal id), ``agent_account`` (an agent account, named by
its account id or its ``agent:`` principal id) or ``omnigent_agent`` (an
agent handle). This module only extracts tokens; whether a target actually
exists is decided by the chat store, which leaves unknown targets as
literal text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_MENTION_RE = re.compile(r"<@(user|agent_account|omnigent_agent):([^<>\r\n]+)>")
_AGENT_PRINCIPAL_PREFIX = "agent:"


@dataclass(frozen=True)
class MentionToken:
    """One mention token found in a message body.

    :param kind: ``"user"``, ``"agent_account"`` or ``"omnigent_agent"``.
    :param target_id: The principal id or agent handle the token names. An
        ``agent_account`` target is always the ``agent:<account_id>`` principal.
    :param text: The complete token as written in the body.
    """

    kind: str
    target_id: str
    text: str = field(default="", compare=False)


def _canonical_target(kind: str, target_id: str) -> str:
    """Name an agent account by its principal id, however the token spells it."""
    if kind == "agent_account" and not target_id.startswith(_AGENT_PRINCIPAL_PREFIX):
        return _AGENT_PRINCIPAL_PREFIX + target_id
    return target_id


def parse_mentions(body: str) -> list[MentionToken]:
    """Return the mention tokens in *body*, in order of appearance.

    Anything that is not exactly ``<@kind:target>`` with a known kind is
    ignored here and stays literal text in the stored body.

    :param body: The message text to scan.
    :returns: The recognised tokens, possibly with duplicate targets.
    """
    return [
        MentionToken(
            kind=match.group(1),
            target_id=_canonical_target(match.group(1), match.group(2)),
            text=match.group(0),
        )
        for match in _MENTION_RE.finditer(body)
    ]
