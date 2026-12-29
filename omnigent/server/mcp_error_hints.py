"""Recovery hints for MCP tool errors: what the calling model should do next.

``retryable`` means the call can succeed after following ``hint``; for a wrong
argument that is a changed call, not the same one again.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# Where the caller finds a valid value for an id argument.
_ID_SOURCES = {
    "session_id": "list_sessions",
    "parent_session_id": "list_sessions",
    "project_id": "list_projects",
    "project": "list_projects",
    "agent_id": "list_agents",
    "agent_name": "list_agents",
    "host_id": "list_hosts",
    "automation_id": "automation_list",
    "extension_id": "list_extensions",
    "elicitation_id": "get_session",
    "file_id": "session_files_read",
    "event_id": "bot_push_deliveries",
    "channel": "chat_list_channels",
    "channel_id": "chat_list_channels",
}
# The arguments a "<noun> not found" message can be about.
_NOUN_ARGUMENTS = {
    "session": ("session_id", "parent_session_id"),
    "conversation": ("session_id", "parent_session_id"),
    "agent": ("agent_id", "agent_name"),
    "project": ("project_id",),
    "host": ("host_id",),
    "task": ("automation_id",),
    "extension": ("extension_id",),
    "file": ("file_id",),
    "channel": ("channel", "channel_id"),
}
# Anchored: a path, an environment, or a two-word noun in the message is not one of these.
_NOT_FOUND = re.compile(r"(?:scheduled )?(\w+) not found\b", re.IGNORECASE)
# What the server answers for an id that is not a valid id at all.
_MALFORMED_ID = "Not found."
_RETRYABLE = {
    "invalid_arguments": True,
    "not_found": True,
    "bot_session_quota": True,
    "toolset_not_enabled": False,
    "read_only_mode": False,
}


@dataclass(frozen=True)
class Recovery:
    """Fields a structured tool error gains."""

    code: str
    retryable: bool
    hint: str


def set_argument(parameter: str, expected: str | None = None) -> str:
    """Hint to set *parameter*; an id without *expected* points at the tool that lists it."""
    if expected is None:
        source = _ID_SOURCES.get(parameter)
        expected = f"a value from {source}" if source else "a non-empty string"
    return f"Set {parameter} to {expected}."


def id_format(parameter: str) -> str | None:
    """What an id with invalid characters must look like, or ``None`` when a tool lists it."""
    return None if parameter in _ID_SOURCES else "an id without spaces, slashes, ?, or #"


def recovery(
    *,
    code: str | None,
    http_status: int | None,
    message: str,
    next_step: str | None,
    args: Mapping[str, Any],
) -> Recovery | None:
    """How to recover from a tool failure, or ``None`` when no advice is certain.

    :param code: The failure's code. ``None`` is a refused argument, or a route
        that answered without one.
    :param next_step: The hint the failure was raised with, if any.
    :param args: The call's arguments; only their names reach the hint.
    """
    if next_step is not None:
        code = code or "invalid_arguments"
        return Recovery(code, _RETRYABLE.get(code, True), next_step)
    if code == "not_found" or (code is None and http_status == 404):
        hint = _not_found_hint(message, args)
        if hint is not None:
            return Recovery("not_found", True, hint)
    return None


def _not_found_hint(message: str, args: Mapping[str, Any]) -> str | None:
    if message == _MALFORMED_ID:
        passed = [name for name in args if name.endswith(("_id", "_ids")) and args[name]]
    elif named := _NOT_FOUND.match(message):
        passed = [name for name in _NOUN_ARGUMENTS.get(named[1].lower(), ()) if args.get(name)]
    else:
        return None
    # An id without a known source could be the wrong one, so naming the others would mislead.
    if not passed or any(name not in _ID_SOURCES for name in passed):
        return None
    checks = " and ".join(f"{name} against {_ID_SOURCES[name]}" for name in passed)
    return f"Check {checks}, then call again with a valid value."
