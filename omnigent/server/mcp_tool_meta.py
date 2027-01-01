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
    "get_elicitation answer_elicitation approvals_pending "
    "send_feedback feedback_digest"
)
_WORKSPACE = (
    "list_hosts list_harnesses "
    "session_files_read session_file_delete "
    "session_workspace_read session_workspace_write "
    "session_github_read session_github_write "
    "session_comments_list session_comments_write "
    "host_fs_read host_fs_mkdir "
    "session_mcp_list session_mcp_write "
    "list_skills list_extensions get_extension"
)
_ADMIN = (
    "manage_session_read manage_session_write "
    "project_read project_write "
    "policy_read policy_write "
    "session_access_read session_access_write "
    "sharing_get sharing_set"
)
_AUTOMATIONS = (
    "automation_create automation_list automation_get automation_update "
    "automation_delete automation_run_now automation_runs_list"
)
_ONBOARDING = (
    "onboarding_get_guide onboarding_status onboarding_start onboarding_submit_answers "
    "onboarding_review onboarding_approve onboarding_suspend onboarding_reset onboarding_import "
    "project_provision onboarding_delegate onboarding_register_callback"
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
    "chat_list_channels chat_list_members chat_read chat_unread "
    # Split read tools
    "session_files_read session_workspace_read session_github_read "
    "manage_session_read session_comments_list host_fs_read "
    "project_read policy_read session_mcp_list session_access_read sharing_get "
    "feedback_digest"
)

# Reads that can return text chosen by users, agents, repositories, GitHub, or files,
# including names, titles, and labels. Their result text is fenced as untrusted data.
UNTRUSTED_READ_TOOLS = _names(
    "chat_read chat_unread chat_list_channels chat_list_members "
    "list_agents list_hosts list_projects list_sessions list_skills "
    "get_session get_session_items manage_session_read session_mcp_list "
    "session_access_read get_elicitation approvals_pending "
    "session_files_read session_workspace_read session_github_read "
    "session_comments_list host_fs_read project_read policy_read "
    "automation_list automation_get automation_runs_list onboarding_status "
    "feedback_digest"
)

# Reads limited to data of the server and its operator. Not fenced.
# Every read tool must be in exactly one of the three sets.
SERVER_READ_TOOLS = _names(
    "health info list_harnesses list_extensions get_extension bot_push_deliveries sharing_get"
)

# The only unfenced read of written instructions: the bot must follow the operator's guide.
# Valid only while agents cannot write the guide file; otherwise fence it.
OPERATOR_GUIDE_TOOLS = _names("onboarding_get_guide")

# Actions that return file contents. ``structuredContent`` carries them verbatim.
FILE_CONTENT_ACTIONS: dict[str, frozenset[str]] = {
    "session_files_read": frozenset({"content"}),
    "session_workspace_read": frozenset({"read", "diff"}),
}

# Reads whose result is large enough that sending it twice, as text and as
# ``structuredContent``, would matter for a client that gives both to its model.
READ_HEAVY_TOOLS = _names("get_session_items session_workspace_read")

# Writes that can delete, revoke, reset, stop, or run a shell.
DESTRUCTIVE_TOOLS = _names(
    "session_file_delete session_workspace_write manage_session_write "
    "session_comments_write project_write policy_write "
    "session_mcp_write session_access_write "
    "automation_delete stop_session onboarding_reset "
    "onboarding_suspend onboarding_delegate bot_push_rotate_secret"
)

# Tools that reach beyond the server's own database: runners, hosts, GitHub,
# shells, webhooks, or an LLM.
OPEN_WORLD_TOOLS = _names(
    "create_session send_message "
    "session_workspace_read session_workspace_write "
    "session_github_read session_github_write "
    "host_fs_read host_fs_mkdir "
    "bot_push_retry automation_run_now onboarding_register_callback"
)

# Never allowed for an agent token, so not advertised to one.
AGENT_HIDDEN_TOOLS = _names(
    "onboarding_approve bot_push_rotate_secret project_provision onboarding_delegate"
)

# Advertised and callable only while ``mcp_feedback`` is on. ``send_feedback`` is the
# one write without ``confirm``: it only stores a redacted report.
FEEDBACK_TOOLS = _names("send_feedback feedback_digest")

# Role presets an owner can bind to an agent account (``mcp_preset``). ``admin`` is
# the full agent catalog; ``observer`` is every read tool.
MCP_PRESETS = ("lead", "observer", "admin")

# Writes a lead may use. Every other write is refused, including new ones.
_LEAD_WRITES = _names(
    "create_session send_message interrupt_turn stop_session answer_elicitation "
    "manage_session_write session_github_write session_comments_write "
    "chat_post chat_open_dm chat_mark_read onboarding_submit_answers send_feedback"
)
LEAD_TOOLS = (READ_ONLY_TOOLS - {"policy_read"}) | _LEAD_WRITES

# Old mixed-action tool names kept as hidden aliases for backward compatibility.
# These are not advertised in tools/list but tools/call still routes them.
MIXED_ALIASES = frozenset(
    {
        "session_files",
        "session_workspace",
        "session_github",
        "manage_session",
        "session_comments",
        "host_fs",
        "project",
        "policy",
        "session_mcp",
        "session_access",
        "sharing",
    }
)

# Which actions on each alias are reads (never change state).
_ALIAS_READ_ACTIONS: dict[str, frozenset[str]] = {
    "session_files": frozenset({"list", "get", "content"}),
    "session_workspace": frozenset({"list", "read", "search", "changes", "diff"}),
    "session_github": frozenset({"info", "ci", "changes", "diff"}),
    "manage_session": frozenset({"children", "agent", "labels"}),
    "session_comments": frozenset({"list"}),
    "host_fs": frozenset({"list", "worktrees"}),
    "project": frozenset({"get", "usage", "order"}),
    "policy": frozenset({"list", "get", "registry"}),
    "session_mcp": frozenset({"list"}),
    "session_access": frozenset({"list", "owner"}),
    "sharing": frozenset({"get"}),
}

# Canonical read tool for each alias.
_ALIAS_READ_TOOL: dict[str, str] = {
    "session_files": "session_files_read",
    "session_workspace": "session_workspace_read",
    "session_github": "session_github_read",
    "manage_session": "manage_session_read",
    "session_comments": "session_comments_list",
    "host_fs": "host_fs_read",
    "project": "project_read",
    "policy": "policy_read",
    "session_mcp": "session_mcp_list",
    "session_access": "session_access_read",
    "sharing": "sharing_get",
}

# Canonical write tool for each alias.
_ALIAS_WRITE_TOOL: dict[str, str] = {
    "session_files": "session_file_delete",
    "session_workspace": "session_workspace_write",
    "session_github": "session_github_write",
    "manage_session": "manage_session_write",
    "session_comments": "session_comments_write",
    "host_fs": "host_fs_mkdir",
    "project": "project_write",
    "policy": "policy_write",
    "session_mcp": "session_mcp_write",
    "session_access": "session_access_write",
    "sharing": "sharing_set",
}

# Permissive argument sets for legacy mixed aliases used by validate_tool_arguments.
# They accept the full union of old read+write arguments so existing bots keep working.
ALIAS_PROPERTIES: dict[str, frozenset[str]] = {
    "session_files": frozenset({"action", "session_id", "file_id", "limit", "confirm"}),
    "session_workspace": frozenset(
        {
            "action",
            "session_id",
            "environment_id",
            "path",
            "base",
            "q",
            "content",
            "old_text",
            "new_text",
            "command",
            "timeout",
            "confirm",
        }
    ),
    "session_github": frozenset(
        {
            "action",
            "session_id",
            "path",
            "pr_url",
            "url",
            "pr_action",
            "account",
            "remote",
            "confirm",
        }
    ),
    "manage_session": frozenset(
        {
            "action",
            "session_id",
            "title",
            "archived",
            "project_id",
            "labels",
            "model_override",
            "reasoning_effort",
            "workspace",
            "host_id",
            "expected_model_override",
            "agent_id",
            "host_type",
            "delete_branch",
            "limit",
            "confirm",
        }
    ),
    "session_comments": frozenset(
        {
            "action",
            "session_id",
            "comment_id",
            "comment_ids",
            "path",
            "body",
            "status",
            "start_index",
            "end_index",
            "anchor_content",
            "instruction",
            "confirm",
        }
    ),
    "host_fs": frozenset({"action", "host_id", "path", "confirm"}),
    "project": frozenset(
        {"action", "project_id", "name", "config", "ordered_project_ids", "confirm"}
    ),
    "policy": frozenset(
        {
            "action",
            "scope",
            "session_id",
            "policy_id",
            "name",
            "type",
            "handler",
            "factory_params",
            "enabled",
            "event",
            "confirm",
        }
    ),
    "session_mcp": frozenset(
        {
            "action",
            "session_id",
            "name",
            "transport",
            "url",
            "command",
            "args",
            "description",
            "confirm",
        }
    ),
    "session_access": frozenset({"action", "session_id", "user_id", "level", "confirm"}),
    "sharing": frozenset(
        {
            "action",
            "sharing_mode",
            "public_sharing",
            "public_sharing_max_level",
            "default_public_sessions",
            "confirm",
        }
    ),
}


# Allowed action values for each split tool, enforced before dispatch.
# This is checked in validate_tool_arguments so a wrong action is caught
# before _call_tool runs — before any backend HTTP call.
SPLIT_TOOL_ACTIONS: dict[str, frozenset[str]] = {
    "session_files_read": frozenset({"list", "get", "content"}),
    "session_workspace_read": frozenset({"list", "read", "search", "changes", "diff"}),
    "session_workspace_write": frozenset({"write", "edit", "delete", "shell"}),
    "session_github_read": frozenset({"info", "ci", "changes", "diff"}),
    "session_github_write": frozenset({"attach_pr", "preferences"}),
    "manage_session_read": frozenset({"children", "agent", "labels"}),
    "manage_session_write": frozenset({"update", "fork", "delete", "reset_model"}),
    "session_comments_write": frozenset({"add", "update", "delete", "send"}),
    "host_fs_read": frozenset({"list", "worktrees"}),
    "project_read": frozenset({"get", "usage", "order"}),
    "project_write": frozenset({"create", "update", "delete", "order"}),
    "policy_read": frozenset({"list", "get", "registry"}),
    "policy_write": frozenset({"create", "update", "delete", "evaluate"}),
    "session_mcp_write": frozenset({"create", "update", "delete"}),
    "session_access_read": frozenset({"list", "owner"}),
    "session_access_write": frozenset({"grant", "revoke"}),
}


def toolset_of(name: str) -> str | None:
    """Toolset that owns *name*, or ``None`` for an unknown tool."""
    return TOOLSET_BY_TOOL.get(name)


def catalog_order(name: str) -> tuple[int, str]:
    """Sort key for ``tools/list``: :data:`TOOLSETS` order, then tool name.

    A tool without a toolset sorts after every known one.
    """
    toolset = toolset_of(name)
    return (len(TOOLSETS) if toolset is None else TOOLSETS.index(toolset), name)


def is_read_only(name: str) -> bool:
    """Whether calling *name* can never change state."""
    return name in READ_ONLY_TOOLS


def preset_allows(preset: str | None, name: str) -> bool:
    """Whether role *preset* permits the canonical tool *name*.

    ``None`` is an account without a preset. An unknown value permits nothing.
    """
    if preset is None or preset == "admin":
        return True
    if preset == "observer":
        return name in READ_ONLY_TOOLS
    return preset == "lead" and name in LEAD_TOOLS


def presets_allowing(name: str) -> tuple[str, ...]:
    """The role presets that permit the canonical tool *name*."""
    return tuple(preset for preset in MCP_PRESETS if preset_allows(preset, name))


def preset_allows_chat_route(preset: str | None, method: str, path: str) -> bool:
    """Whether role *preset* permits a direct ``/v1/chat`` request.

    The token also works there, so the same limits hold: an observer only
    reads, and a lead may not use the bot-push account routes to write.
    """
    if preset is None or preset == "admin":
        return True
    if preset not in MCP_PRESETS:
        return False
    if method in ("GET", "HEAD"):
        return True
    return preset == "lead" and not path.startswith("/v1/chat/agent-accounts")


def alias_canonical(
    name: str,
    action: str | None,
    args: dict[str, object] | None = None,
) -> str:
    """Canonical tool name for a mixed-alias call.

    Returns the read-side tool when *action* is a read action, otherwise the
    write-side tool. Non-alias names are returned unchanged.

    *args* is used to disambiguate project+order: without ``ordered_project_ids``
    the call reads the current order (GET); with it the call writes a new order
    (PUT). Pass the full argument dict when available.
    """
    read_actions = _ALIAS_READ_ACTIONS.get(name)
    if read_actions is None:
        return name
    # project+order is a read only when no ordered_project_ids is supplied.
    if name == "project" and action == "order":
        if args is None or "ordered_project_ids" not in args:
            return _ALIAS_READ_TOOL[name]
        return _ALIAS_WRITE_TOOL[name]
    if action in read_actions:
        return _ALIAS_READ_TOOL[name]
    return _ALIAS_WRITE_TOOL[name]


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
