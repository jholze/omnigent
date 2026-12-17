"""Per-tool MCP metadata: behaviour annotations and toolset membership.

One table drives ``annotations`` on every catalog (core, extension, automation,
onboarding, bot-push), the ``?toolsets=`` filter, and the ``?read_only=true``
guard, so a tool cannot be advertised in one place and gated in another.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

TOOLSETS = ("core", "workspace", "admin", "automations", "onboarding", "chat", "bot_push")

_CORE = (
    "health info list_agents list_projects list_sessions get_session get_session_items "
    "create_session send_message interrupt_turn stop_session "
    "get_elicitation answer_elicitation approvals_pending"
)
_WORKSPACE = (
    "list_hosts list_harnesses session_files session_workspace session_github "
    "session_comments host_fs session_mcp list_skills list_extensions get_extension"
)
_ADMIN = "manage_session project policy session_access sharing"
_AUTOMATIONS = (
    "automation_create automation_list automation_get automation_update "
    "automation_delete automation_run_now automation_runs_list"
)
_ONBOARDING = (
    "onboarding_get_guide onboarding_status onboarding_start onboarding_submit_answers "
    "onboarding_review onboarding_approve onboarding_suspend onboarding_reset onboarding_import"
)
_CHAT = (
    "chat_list_channels chat_read chat_post chat_open_dm chat_list_members "
    "chat_unread chat_mark_read"
)
_BOT_PUSH = "bot_push_deliveries bot_push_retry bot_push_rotate_secret"


def _names(text: str) -> frozenset[str]:
    return frozenset(text.split())


TOOLSET_BY_TOOL: dict[str, str] = {
    name: toolset
    for toolset, names in zip(
        TOOLSETS,
        (_CORE, _WORKSPACE, _ADMIN, _AUTOMATIONS, _ONBOARDING, _CHAT, _BOT_PUSH),
        strict=True,
    )
    for name in names.split()
}

# Pure reads: no state change anywhere.
READ_ONLY_TOOLS = _names(
    "health info list_agents list_hosts list_harnesses list_projects list_sessions "
    "get_session get_session_items get_elicitation approvals_pending bot_push_deliveries "
    "list_skills list_extensions get_extension automation_list automation_get "
    "automation_runs_list onboarding_get_guide onboarding_status "
    "chat_list_channels chat_list_members chat_read chat_unread"
)

# Writes that can delete, revoke, reset, stop, or run a shell.
DESTRUCTIVE_TOOLS = _names(
    "session_files session_workspace manage_session session_comments project policy "
    "session_mcp session_access automation_delete stop_session onboarding_reset "
    "onboarding_suspend bot_push_rotate_secret"
)

# Tools that reach beyond the server's own database: runners, hosts, GitHub,
# shells, webhooks, or an LLM.
OPEN_WORLD_TOOLS = _names(
    "create_session send_message session_workspace session_github host_fs "
    "bot_push_retry automation_run_now"
)

# Never allowed for an agent token, so not advertised to one.
AGENT_HIDDEN_TOOLS = frozenset({"onboarding_approve", "bot_push_rotate_secret"})


def toolset_of(name: str) -> str | None:
    """Toolset that owns *name*, or ``None`` for an unknown tool."""
    return TOOLSET_BY_TOOL.get(name)


def is_read_only(name: str) -> bool:
    """Whether calling *name* can never change state."""
    return name in READ_ONLY_TOOLS


def annotate_tools(tools: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fill the MCP behaviour hints on each tool without overriding explicit ones."""
    result = list(tools)
    for tool in result:
        name = tool["name"]
        read_only = name in READ_ONLY_TOOLS
        hints = tool.setdefault("annotations", {})
        hints.setdefault("readOnlyHint", read_only)
        hints.setdefault("destructiveHint", name in DESTRUCTIVE_TOOLS)
        hints.setdefault("openWorldHint", name in OPEN_WORLD_TOOLS)
    return result


def parse_toolsets(raw: str) -> frozenset[str]:
    """Parse a comma-separated ``toolsets`` value.

    :raises ValueError: when a name is not one of :data:`TOOLSETS`.
    """
    names = [part.strip().lower() for part in raw.split(",") if part.strip()]
    unknown = sorted(set(names) - set(TOOLSETS))
    if unknown:
        raise ValueError(f"unknown toolset: {', '.join(unknown)}")
    return frozenset(names)
