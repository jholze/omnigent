"""MCP tools beyond the core session drive.

Each tool calls an existing ``/v1`` route through :class:`omnigent.server.mcp_endpoint._Api`.
Writes return the planned request unless ``confirm`` is boolean true. Deletes and
revokes add ``will_lose``, naming what that request destroys.

Not exposed, because the route does not do what a JSON tool would imply:

* Session file upload and agent-bundle replace are multipart, not JSON.
* ``comments/send`` marks comments addressed and returns ``formatted_message``.
  It does not post a turn; ``send_message`` does that.
* Labels have a GET route. Writes merge through ``PATCH /v1/sessions/{id}``.
* ``model-override/reset`` clears a selection only while ``expected_model_override``
  is still current. It is not an unconditional reset.
* Policy evaluate exists only per session. Global policies are ``type=python``
  and must name a registry handler.
* Environment and GitHub per-file diffs are mounted but omitted from ``openapi.json``.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import quote, unquote

from omnigent.server.mcp_endpoint import (
    _CONFIRM_HELP,
    IDEMPOTENCY_KEY_PROPERTY,
    InvalidArgument,
    ToolFailure,
    _Api,
    _optional_int,
    _optional_str,
    _preview,
    _require_id,
    _require_present_str,
    _resolve_agent_id,
    _session_path,
    _timeout_seconds,
    _watch_posted,
    _with_query,
    validate_tool_arguments,
)
from omnigent.server.mcp_tool_meta import annotate_tools
from omnigent.util.reasoning_effort import EFFORT_CLEAR_VALUES

NOT_AN_EXTENSION = object()

_Handler = Callable[[_Api, dict[str, Any]], Awaitable[Any]]

_SESSION = {"type": "string", "description": "Session id."}
_CONFIRM = {"type": "boolean", "description": _CONFIRM_HELP}
_ENV = {
    "type": "string",
    "description": "Environment id. Defaults to default.",
}

_PATH_FORMAT = "a path without empty, . or .. segments"

_ELICIT_ACTIONS = {
    "accept": "accept",
    "approve": "accept",
    "decline": "decline",
    "deny": "decline",
    "cancel": "cancel",
}


def bot_push_tool_definitions() -> list[dict[str, Any]]:
    """``bot_push_*`` tools, listed only when agent onboarding is on."""
    return [
        _tool(
            "bot_push_deliveries",
            "Bot-push delivery log: event, status, attempts, last HTTP code, next attempt. "
            "A bot sees its own account; an owner its accounts; an admin all. No payloads.",
            {
                "account_id": {
                    "type": "string",
                    "description": "Account id, or self. Omit for every visible account.",
                },
                "limit": {"type": "integer"},
            },
            [],
        ),
        _tool(
            "bot_push_retry",
            "Set a dead-lettered bot-push delivery back to pending so it is sent again. Dry-run "
            "unless confirm is true.",
            {
                "event_id": {"type": "string"},
                "account_id": {"type": "string", "description": "Account id; default self."},
                "confirm": _CONFIRM,
            },
            ["event_id"],
        ),
        _tool(
            "bot_push_rotate_secret",
            "Rotate the bot-push signing secret. The new value is shown once; the old one still "
            "signs during a short overlap. Dry-run unless confirm is true.",
            {
                "account_id": {"type": "string", "description": "Account id; default self."},
                "confirm": _CONFIRM,
            },
            [],
        ),
    ]


def extension_tool_definitions() -> list[dict[str, Any]]:
    """Tool descriptors appended to the core catalog."""
    return [
        _tool(
            "get_elicitation",
            "Read one elicitation: a question or approval a session is waiting on.",
            {"session_id": _SESSION, "elicitation_id": {"type": "string"}},
            ["session_id", "elicitation_id"],
        ),
        _tool(
            "answer_elicitation",
            "Answer an elicitation of a session. approve/deny mean accept/decline; text is sent "
            "as content.text. wait:true returns when the turn ends. Dry-run unless confirm is "
            "true.",
            {
                "session_id": _SESSION,
                "elicitation_id": {"type": "string"},
                "action": _enum(("accept", "approve", "decline", "deny", "cancel"), "Verdict."),
                "content": {"type": "object", "description": "Form fields. Merged with text."},
                "text": {"type": "string", "description": "Answer text. Stored as content.text."},
                "wait": {"type": "boolean", "description": "After confirm, wait for the turn."},
                "timeout_seconds": {"type": "number"},
                "confirm": _CONFIRM,
            },
            ["session_id", "elicitation_id", "action"],
        ),
        _tool(
            "approvals_pending",
            "List tool approvals escalated to the project bots you are a member of "
            "(state pending_bot). Answer one with answer_elicitation; the first answer wins.",
            {"project_id": {"type": "string", "description": "Only this project."}},
            [],
        ),
        # --- session_files (split) ---
        _tool(
            "session_files_read",
            "Files attached to a session: list, get metadata, or read content. For files in the "
            "working directory use session_workspace_read. Uploading is not a tool.",
            {
                "action": _enum(("list", "get", "content"), "What to do."),
                "session_id": _SESSION,
                "file_id": {"type": "string"},
                "limit": {"type": "integer"},
            },
            ["action", "session_id"],
        ),
        _tool(
            "session_file_delete",
            "Delete one file attached to a session, not a workspace file. The preview names it "
            "in will_lose. Dry-run unless confirm is true.",
            {
                "session_id": _SESSION,
                "file_id": {"type": "string"},
                "confirm": _CONFIRM,
            },
            ["session_id", "file_id"],
        ),
        # --- session_workspace (split) ---
        _tool(
            "session_workspace_read",
            "Files in the session's working directory: list, read, search, changes, or diff. "
            "For attached files use session_files_read; for the pull request use "
            "session_github_read.",
            {
                "action": _enum(("list", "read", "search", "changes", "diff"), "What to do."),
                "session_id": _SESSION,
                "environment_id": _ENV,
                "path": {
                    "type": "string",
                    "description": "Workspace-relative path, or host path.",
                },
                "base": _enum(("workspace", "host"), "host lists an absolute path."),
                "q": {"type": "string", "description": "Search substring."},
            },
            ["action", "session_id"],
        ),
        _tool(
            "session_workspace_write",
            "Write, edit, or delete workspace files, or run a shell command (owner-only). The "
            "delete preview names the path in will_lose. Dry-run unless confirm is true.",
            {
                "action": _enum(("write", "edit", "delete", "shell"), "What to do."),
                "session_id": _SESSION,
                "environment_id": _ENV,
                "path": {
                    "type": "string",
                    "description": "Workspace-relative path, or host path.",
                },
                "base": _enum(("workspace", "host"), "host lists an absolute path."),
                "content": {"type": "string", "description": "Replacement file text for write."},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "command": {
                    "type": "string",
                    "description": "Shell command. Owner-only, no approval gate.",
                },
                "timeout": {"type": "number", "description": "Shell timeout in seconds."},
                "confirm": _CONFIRM,
            },
            ["action", "session_id"],
        ),
        # --- session_github (split) ---
        _tool(
            "session_github_read",
            "GitHub info, CI runs, changes, or diff for the session's pull request. ci lists each "
            "check's state, whether it is required, and the overall state. For local files and "
            "changes use session_workspace_read.",
            {
                "action": _enum(("info", "ci", "changes", "diff"), "What to do."),
                "session_id": _SESSION,
                "path": {"type": "string", "description": "File path for a per-file diff."},
                "pr_url": {"type": "string"},
            },
            ["action", "session_id"],
        ),
        _tool(
            "session_github_write",
            "Attach or remove a pull request on the session, or set its GitHub account "
            "preferences. Dry-run unless confirm is true.",
            {
                "action": _enum(("attach_pr", "preferences"), "What to do."),
                "session_id": _SESSION,
                "pr_url": {"type": "string", "description": "PR URL for preferences."},
                "url": {"type": "string", "description": "Pull request URL for attach_pr."},
                "pr_action": _enum(
                    ("attach", "remove"),
                    "attach links the PR (default); remove unlinks it.",
                ),
                "account": {"type": "string"},
                "remote": {"type": "string"},
                "confirm": _CONFIRM,
            },
            ["action", "session_id"],
        ),
        # --- manage_session (split) ---
        _tool(
            "manage_session_read",
            "Read a session's children, agent config, or labels. For its state use get_session.",
            {
                "action": _enum(("children", "agent", "labels"), "What to do."),
                "session_id": _SESSION,
                "limit": {"type": "integer", "description": "Page size for children."},
            },
            ["action", "session_id"],
        ),
        _tool(
            "manage_session_write",
            "Change a session: update (title, archive, labels, model, effort, project, workspace, "
            "host), fork, delete, or reset_model. The delete preview names what is removed. "
            "Dry-run unless confirm is true.",
            {
                "action": _enum(("update", "fork", "delete", "reset_model"), "What to do."),
                "session_id": _SESSION,
                "title": {"type": "string"},
                "archived": {"type": "boolean"},
                "project_id": {
                    "type": "string",
                    "description": "Project id, or empty string to unfile.",
                },
                "labels": {"type": "object", "description": "String labels merged by PATCH."},
                "model_override": {
                    "type": "string",
                    "description": "Set, or default/off/reset to clear.",
                },
                "reasoning_effort": {
                    "type": "string",
                    "description": "For update: set, or default/off/reset or empty to clear.",
                },
                "workspace": {
                    "type": "string",
                    "description": "Absolute workspace path. Rebinds an idle session.",
                },
                "host_id": {
                    "type": "string",
                    "description": "Host id owned by the caller. Rebinds an idle session.",
                },
                "expected_model_override": {
                    "type": "string",
                    "description": "Selection reset_model clears, only if it is still current.",
                },
                "agent_id": {"type": "string", "description": "Built-in agent for a fork."},
                "host_type": _enum(("external", "managed"), "How a fork obtains its host."),
                "delete_branch": {
                    "type": "boolean",
                    "description": "Also remove a server-created worktree and branch.",
                },
                "confirm": _CONFIRM,
            },
            ["action", "session_id"],
        ),
        # --- session_comments (split) ---
        _tool(
            "session_comments_list",
            "List review comments on a session, optionally for one path.",
            {
                "session_id": _SESSION,
                "path": {"type": "string"},
            },
            ["session_id"],
        ),
        _tool(
            "session_comments_write",
            "Add, update, delete, or send review comments; send marks them addressed. The "
            "delete preview names the comment. Dry-run unless confirm is true.",
            {
                "action": _enum(("add", "update", "delete", "send"), "What to do."),
                "session_id": _SESSION,
                "comment_id": {"type": "string"},
                "comment_ids": {"type": "array", "items": {"type": "string"}},
                "path": {"type": "string"},
                "body": {"type": "string"},
                "status": {"type": "string"},
                "start_index": {"type": "integer"},
                "end_index": {"type": "integer"},
                "anchor_content": {"type": "string"},
                "instruction": {"type": "string"},
                "confirm": _CONFIRM,
            },
            ["action", "session_id"],
        ),
        # --- host_fs (split) ---
        _tool(
            "host_fs_read",
            "List a directory or the git worktrees on a live host. For a session's files use "
            "session_workspace_read.",
            {
                "action": _enum(("list", "worktrees"), "What to do."),
                "host_id": {"type": "string", "description": "Host id from list_hosts."},
                "path": {"type": "string"},
            },
            ["action", "host_id"],
        ),
        _tool(
            "host_fs_mkdir",
            "Create a directory on a live host. Dry-run unless confirm is true.",
            {
                "host_id": {"type": "string", "description": "Host id from list_hosts."},
                "path": {"type": "string"},
                "confirm": _CONFIRM,
            },
            ["host_id", "path"],
        ),
        # --- project (split) ---
        _tool(
            "project_read",
            "Read one project (get), its usage, or the project order. To list projects use "
            "list_projects.",
            {
                "action": _enum(("get", "usage", "order"), "What to do."),
                "project_id": {"type": "string"},
            },
            ["action"],
        ),
        _tool(
            "project_write",
            "Create, update, delete, or reorder projects. Deleting keeps the sessions, unfiled. "
            "order with null ordered_project_ids sorts alphabetically. Dry-run unless confirm "
            "is true.",
            {
                "action": _enum(("create", "update", "delete", "order"), "What to do."),
                "project_id": {"type": "string"},
                "name": {"type": "string"},
                "config": {"type": "object"},
                "ordered_project_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Manual order. null selects alphabetical.",
                },
                "confirm": _CONFIRM,
            },
            ["action"],
        ),
        # --- policy (split) ---
        _tool(
            "policy_read",
            "List policies, get one, or read the policy registry. scope is session (default) or "
            "global.",
            {
                "action": _enum(("list", "get", "registry"), "What to do."),
                "scope": _enum(
                    ("session", "global"), "Defaults to session. registry ignores this."
                ),
                "session_id": _SESSION,
                "policy_id": {"type": "string"},
            },
            ["action"],
        ),
        _tool(
            "policy_write",
            "Create, update, delete, or evaluate policies. evaluate can rewrite content. The "
            "delete preview names the policy that stops applying. Dry-run unless confirm is "
            "true.",
            {
                "action": _enum(("create", "update", "delete", "evaluate"), "What to do."),
                "scope": _enum(("session", "global"), "Defaults to session."),
                "session_id": _SESSION,
                "policy_id": {"type": "string"},
                "name": {"type": "string"},
                "type": _enum(("python", "url"), "Global policies only accept python."),
                "handler": {"type": "string"},
                "factory_params": {"type": "object"},
                "enabled": {"type": "boolean"},
                "event": {
                    "type": "object",
                    "description": "EvaluationRequest event, including type.",
                },
                "confirm": _CONFIRM,
            },
            ["action"],
        ),
        # --- session_mcp (split) ---
        _tool(
            "session_mcp_list",
            "List the MCP servers of the session's agent.",
            {
                "session_id": _SESSION,
            },
            ["session_id"],
        ),
        _tool(
            "session_mcp_write",
            "Create, update, or delete MCP servers of the session's agent; this changes the "
            "agent bundle. The delete preview names the server. Dry-run unless confirm is true.",
            {
                "action": _enum(("create", "update", "delete"), "What to do."),
                "session_id": _SESSION,
                "name": {"type": "string"},
                "transport": _enum(("http", "stdio"), "http needs url. stdio needs command."),
                "url": {"type": "string"},
                "command": {"type": "string"},
                "args": {"type": "array", "items": {"type": "string"}},
                "description": {"type": "string"},
                "confirm": _CONFIRM,
            },
            ["action", "session_id"],
        ),
        _tool(
            "list_skills",
            "List skills of a session (session_id) or of a host (host_id, harness, and path).",
            {
                "session_id": _SESSION,
                "host_id": {"type": "string"},
                "harness": {"type": "string"},
                "path": {"type": "string"},
            },
            [],
        ),
        _tool(
            "list_extensions",
            "List extensions installed on the server.",
            {},
            [],
        ),
        _tool(
            "get_extension",
            "Read one installed extension by id.",
            {"extension_id": {"type": "string"}},
            ["extension_id"],
        ),
        # --- session_access (split) ---
        _tool(
            "session_access_read",
            "List who has access to a session, or read its owner.",
            {
                "action": _enum(("list", "owner"), "What to do."),
                "session_id": _SESSION,
            },
            ["action", "session_id"],
        ),
        _tool(
            "session_access_write",
            "Grant or revoke a user's access to a session. The revoke preview names the user "
            "who loses access. Dry-run unless confirm is true.",
            {
                "action": _enum(("grant", "revoke"), "What to do."),
                "session_id": _SESSION,
                "user_id": {"type": "string"},
                "level": {"type": "integer", "description": "1 read, 2 edit, 3 manage."},
                "confirm": _CONFIRM,
            },
            ["action", "session_id"],
        ),
        # --- sharing (split) ---
        _tool(
            "sharing_get",
            "Read the server-wide sharing settings. For one session use session_access_read.",
            {},
            [],
        ),
        _tool(
            "sharing_set",
            "Change server-wide sharing settings. A deployment-managed setting is refused. "
            "Dry-run unless confirm is true.",
            {
                "sharing_mode": {"type": "string"},
                "public_sharing": {"type": "boolean"},
                "public_sharing_max_level": {"type": "string"},
                "default_public_sessions": {"type": "string"},
                "confirm": _CONFIRM,
            },
            [],
        ),
    ]


_AUTOMATION_SCOPE = "Owner-scoped. Schedules are RRULEs, not cron."
_AUTOMATION_ID = {"type": "string", "description": "Automation id from automation_list."}
_AUTOMATION_DRY_RUN = "Dry-run unless confirm is true."


def _nullable(json_type: str, description: str) -> dict[str, Any]:
    return {"type": [json_type, "null"], "description": description}


def _automation_fields(*, update: bool) -> dict[str, Any]:
    """Task fields shared by create and update. REST validates every value."""
    clears = " null clears it." if update else ""
    return {
        "name": {"type": "string", "description": "Automation name."},
        "prompt": {"type": "string", "description": "Message each run sends to the agent."},
        "rrule": {
            "type": "string",
            "description": (
                "RFC 5545 RRULE, not cron, e.g. FREQ=WEEKLY;BYDAY=SU;BYHOUR=20;BYMINUTE=0. "
                "Minimum interval 10 minutes."
            ),
        },
        "agent_id": {"type": "string", "description": "data[].id from list_agents."},
        "agent_name": {
            "type": "string",
            "description": "data[].name from list_agents. Resolved to agent_id.",
        },
        "timezone": _nullable(
            "string",
            "IANA timezone for the RRULE. Omitted means UTC; null means the owner's default.",
        ),
        "model": _nullable("string", "Model override for runs (model_override)." + clears),
        "reasoning_effort": _nullable("string", "Reasoning effort for runs." + clears),
        "permission_mode": _nullable("string", "Permission mode for runs." + clears),
        "mcp_services": {
            "type": "array",
            "items": {"type": "string"},
            "description": "MCP services from the owner's connections. [] clears them.",
        },
        "max_cost_usd": _nullable("number", "Cost cap per run, above 0." + clears),
        "workspace": _nullable("string", "Working directory for runs."),
        "host_id": _nullable("string", "Host id from list_hosts."),
        "execution_target": {
            "type": "string",
            "description": "connected_host (default) or managed_sandbox.",
        },
        "overlap_mode": {
            "type": "string",
            "description": "What happens when a run is due while one is still running.",
        },
        "max_retries": _nullable("integer", "Retries after a failed run."),
        "notifications": {"type": "boolean", "description": "Inbox notifications per run."},
        "project_id": _nullable(
            "string", "Project id for run sessions." + (" null unfiles them." if update else "")
        ),
    }


def automation_tool_definitions() -> list[dict[str, Any]]:
    """``automation_*`` tools over ``/v1/scheduled-tasks``, listed only when automations are on."""
    return [
        _tool(
            "automation_create",
            "Create an automation; each run starts a new top-level session. "
            f"{_AUTOMATION_SCOPE} Min interval 10 minutes. Pass agent_id or agent_name. "
            f"{_AUTOMATION_DRY_RUN}",
            {
                **_automation_fields(update=False),
                "idempotency_key": IDEMPOTENCY_KEY_PROPERTY,
                "confirm": _CONFIRM,
            },
            ["name", "prompt", "rrule"],
        ),
        _tool(
            "automation_list",
            f"List the caller's automations as compact rows. {_AUTOMATION_SCOPE} "
            "kind all also lists reminders and timers.",
            {
                "kind": _enum(("automation", "all"), "Defaults to automation."),
                "project_id": {
                    "type": "string",
                    "description": "Keep rows with this project id. Empty string keeps unfiled.",
                },
                "name_contains": {
                    "type": "string",
                    "description": "Keep rows whose name contains this, ignoring case.",
                },
            },
            [],
        ),
        _tool(
            "automation_get",
            f"Read one automation unchanged. {_AUTOMATION_SCOPE} Others' automations answer 404.",
            {"automation_id": _AUTOMATION_ID},
            ["automation_id"],
        ),
        _tool(
            "automation_update",
            f"Change an automation; only passed fields are sent. {_AUTOMATION_SCOPE} "
            f"pause:true and resume:true set state paused or active. {_AUTOMATION_DRY_RUN}",
            {
                "automation_id": _AUTOMATION_ID,
                **_automation_fields(update=True),
                "state": _enum(("active", "paused"), "Delete with automation_delete."),
                "pause": {"type": "boolean", "description": "true sets state paused."},
                "resume": {"type": "boolean", "description": "true sets state active."},
                "confirm": _CONFIRM,
            },
            ["automation_id"],
        ),
        _tool(
            "automation_delete",
            f"Delete an automation and its run history. {_AUTOMATION_SCOPE} "
            f"The preview names the task in will_lose. {_AUTOMATION_DRY_RUN}",
            {"automation_id": _AUTOMATION_ID, "confirm": _CONFIRM},
            ["automation_id"],
        ),
        _tool(
            "automation_run_now",
            f"Start a run now, also for a paused automation. {_AUTOMATION_SCOPE} "
            f"{_AUTOMATION_DRY_RUN}",
            {
                "automation_id": _AUTOMATION_ID,
                "idempotency_key": IDEMPOTENCY_KEY_PROPERTY,
                "confirm": _CONFIRM,
            },
            ["automation_id"],
        ),
        _tool(
            "automation_runs_list",
            f"List an automation's runs, newest first. {_AUTOMATION_SCOPE} "
            "Pass next_cursor as after for the next page.",
            {
                "automation_id": _AUTOMATION_ID,
                "limit": {"type": "integer", "description": "1 to 100. Defaults to 20."},
                "after": {"type": "string", "description": "next_cursor of the previous page."},
            },
            ["automation_id"],
        ),
    ]


async def call_extension(api: _Api, name: str, args: dict[str, Any]) -> Any:
    """Run one extension tool, or :data:`NOT_AN_EXTENSION` when ``name`` is not one."""
    handler = _HANDLERS.get(name)
    if handler is None:
        return NOT_AN_EXTENSION
    return await handler(api, args)


def _tool(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str],
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return annotate_tools([{"name": name, "description": description, "inputSchema": schema}])[0]


def _enum(values: tuple[str, ...], description: str) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": description}


def _sid(args: Mapping[str, Any]) -> str:
    return _require_id(_require_present_str(args.get("session_id"), "session_id"), "session_id")


def _part(args: Mapping[str, Any], name: str) -> str:
    return _require_id(_require_present_str(args.get(name), name), name)


def _nonempty(args: Mapping[str, Any], name: str) -> str:
    value = _require_present_str(args.get(name), name)
    if not value.strip():
        raise InvalidArgument(f"{name} is required", name)
    return value


def _int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidArgument(f"{name} must be an integer", name, "an integer")
    return value


def _flag(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise InvalidArgument(f"{name} must be a boolean", name, "true or false")
    return value


def _action(args: Mapping[str, Any], allowed: tuple[str, ...]) -> str:
    action = args.get("action")
    if action not in allowed:
        choices = ", ".join(allowed)
        raise InvalidArgument(f"action must be one of {choices}", "action", f"one of {choices}")
    return str(action)


def _fixed(action: str, handler: _Handler) -> _Handler:
    """Wrap a multi-action handler so it always runs with a fixed action injected."""

    async def _wrapper(api: _Api, args: dict[str, Any]) -> Any:
        return await handler(api, {**args, "action": action})

    return _wrapper


def _restrict_actions(allowed: tuple[str, ...], handler: _Handler) -> _Handler:
    """Reject actions outside the allowed set before the handler runs.

    Enum values in the JSON Schema are advisory; this enforces the split
    tool's declared action set at dispatch time so a read tool can never
    reach a write route and vice versa.
    """

    async def _wrapper(api: _Api, args: dict[str, Any]) -> Any:
        _action(args, allowed)
        return await handler(api, args)

    return _wrapper


def _object(args: Mapping[str, Any], name: str) -> dict[str, Any]:
    value = args.get(name)
    if not isinstance(value, dict):
        raise InvalidArgument(f"{name} must be an object", name, "a JSON object")
    return value


def _string_map(value: Any, name: str) -> dict[str, str]:
    if not isinstance(value, dict) or any(
        not isinstance(key, str) or not isinstance(item, str) for key, item in value.items()
    ):
        raise InvalidArgument(
            f"{name} must be an object of strings", name, "a JSON object with string values"
        )
    return value


def _string_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise InvalidArgument(f"{name} must be a list of strings", name, "a list of strings")
    return value


def _env_id(args: Mapping[str, Any]) -> str:
    if args.get("environment_id") is None:
        return "default"
    return _part(args, "environment_id")


def _optional_flag(args: Mapping[str, Any], name: str) -> bool | None:
    if name not in args or args.get(name) is None:
        return None
    return _flag(args.get(name), name)


async def _write(
    api: _Api,
    args: Mapping[str, Any],
    method: str,
    path: str,
    body: Any,
    *,
    loss: str | None = None,
    extra: dict[str, Any] | None = None,
) -> Any:
    payload = body if isinstance(body, dict) else {}
    if args.get("confirm") is not True:
        preview: dict[str, Any] = {}
        if loss:
            preview["will_lose"] = loss
        if extra:
            preview.update(extra)
        return _preview(method, path, payload, preview or None)
    result = await api.call(method, path, payload)
    return {"ok": True} if result is None else result


async def _read(api: _Api, method: str, path: str) -> Any:
    return await api.call(method, path)


def _session(session_id: str, *parts: str) -> str:
    path = _session_path(session_id)
    for part in parts:
        path = f"{path}/{quote(part, safe='')}"
    return path


def _check_fs_path(relative: str, name: str = "path") -> str:
    """Reject a filesystem path httpx would send somewhere else.

    ``.`` and ``..`` segments, including percent-encoded ones, are rejected.
    httpx collapses dot segments, so ``DELETE .../filesystem/../../../..``
    would be sent as ``DELETE /v1/sessions/{id}`` while the preview still
    showed the original path. A single leading slash is kept so a host
    absolute path such as ``/tmp/oa-mcp-dir`` can stay in a JSON body.

    :param relative: Caller-supplied path, relative or absolute.
    :param name: Argument name used in the tool error.
    :returns: ``relative`` unchanged when every segment is safe.
    :raises ToolFailure: The path is empty or contains an unsafe segment.
    """
    if not relative or "\\" in relative or "\x00" in relative or relative.startswith("//"):
        raise InvalidArgument(f"{name} contains invalid characters", name, _PATH_FORMAT)
    body = relative[1:] if relative.startswith("/") else relative
    if not body or body.endswith("/"):
        raise InvalidArgument(f"{name} contains invalid characters", name, _PATH_FORMAT)
    for segment in body.split("/"):
        if segment in {"", ".", ".."} or unquote(segment) in {".", ".."}:
            raise InvalidArgument(f"{name} contains invalid characters", name, _PATH_FORMAT)
    return relative


def _encode_url_path(relative: str) -> str:
    """Percent-encode each segment of a path that survived :func:`_check_fs_path`.

    ``safe=''`` encodes everything except unreserved characters, so the
    string appended to the preview is the path httpx will request.
    """
    checked = _check_fs_path(relative)
    body = checked[1:] if checked.startswith("/") else checked
    return "/".join(quote(part, safe="") for part in body.split("/"))


def _joined(base: str, relative: str | None) -> str:
    """Append ``relative`` to ``base`` as the exact URL that will be requested."""
    if not relative:
        return base
    return f"{base}/{_encode_url_path(relative)}"


async def _get_elicitation(api: _Api, args: dict[str, Any]) -> Any:
    return await _read(
        api, "GET", _session(_sid(args), "elicitations", _part(args, "elicitation_id"))
    )


async def _approvals_pending(api: _Api, args: dict[str, Any]) -> Any:
    project_id = _optional_str(args.get("project_id"), "project_id")
    path = "/v1/approvals/pending"
    if project_id:
        path = _with_query(path, {"project_id": _require_id(project_id, "project_id")})
    return await _read(api, "GET", path)


def _push_account(args: Mapping[str, Any]) -> str:
    account_id = _optional_str(args.get("account_id"), "account_id") or "self"
    return _require_id(account_id, "account_id")


async def _bot_push_deliveries(api: _Api, args: dict[str, Any]) -> Any:
    account_id = _optional_str(args.get("account_id"), "account_id")
    path = "/v1/agent-accounts/deliveries"
    if account_id:
        path = f"/v1/agent-accounts/{_require_id(account_id, 'account_id')}/deliveries"
    limit = _optional_int(args.get("limit"), "limit", 1, 500)
    if limit is not None:
        path = _with_query(path, {"limit": limit})
    return await _read(api, "GET", path)


async def _bot_push_retry(api: _Api, args: dict[str, Any]) -> Any:
    event_id = _part(args, "event_id")
    path = f"/v1/agent-accounts/{_push_account(args)}/deliveries/{event_id}/retry"
    return await _write(api, args, "POST", path, {})


async def _bot_push_rotate_secret(api: _Api, args: dict[str, Any]) -> Any:
    path = f"/v1/agent-accounts/{_push_account(args)}/push-secret/rotate"
    return await _write(
        api,
        args,
        "POST",
        path,
        {},
        extra={"effect": "Issues a new signing secret; the current one expires after overlap."},
    )


async def _answer_elicitation(api: _Api, args: dict[str, Any]) -> Any:
    raw = args.get("action")
    if raw not in _ELICIT_ACTIONS:
        raise InvalidArgument(
            "action must be accept, approve, decline, deny, or cancel",
            "action",
            "one of accept, approve, decline, deny, cancel",
        )
    body: dict[str, Any] = {"action": _ELICIT_ACTIONS[str(raw)]}
    content: dict[str, Any] | None = None
    if "content" in args and args.get("content") is not None:
        supplied = args.get("content")
        if not isinstance(supplied, dict):
            raise InvalidArgument("content must be an object", "content", "a JSON object")
        content = dict(supplied)
    text = _optional_str(args.get("text"), "text")
    if text:
        content = {} if content is None else content
        content.setdefault("text", text)
    if content is not None:
        body["content"] = content
    wait = _optional_flag(args, "wait") or False
    budget = _timeout_seconds(args.get("timeout_seconds")) if wait else None
    session_id = _sid(args)
    path = _session(session_id, "elicitations", _part(args, "elicitation_id"), "resolve")
    extra: dict[str, Any] = {
        "effect": "Posts this elicitation verdict. approve means accept and deny means decline."
    }
    if wait and budget is not None:
        extra["wait"] = {
            "stream": f"GET {_session_path(session_id)}/stream?idle=false",
            "timeout_seconds": budget,
        }
    if args.get("confirm") is not True:
        return _preview("POST", path, body, extra)

    async def post() -> Any:
        return await api.call("POST", path, body)

    if not wait or budget is None:
        return await post()
    watched = await _watch_posted(api, session_id, post, budget)
    watched["resolved"] = watched.pop("accepted")
    return watched


async def _session_files(api: _Api, args: dict[str, Any]) -> Any:
    action = _action(args, ("list", "get", "content", "delete"))
    session_id = _sid(args)
    if action == "list":
        limit = args.get("limit")
        return await _read(
            api,
            "GET",
            _with_query(
                _session(session_id, "resources", "files"),
                {"limit": None if limit is None else _int(limit, "limit")},
            ),
        )
    file_id = _part(args, "file_id")
    path = _session(session_id, "resources", "files", file_id)
    if action == "get":
        return await _read(api, "GET", path)
    if action == "content":
        raw = await api.call("GET", f"{path}/content", raw=True)
        try:
            return {"content": raw.decode("utf-8")}
        except UnicodeDecodeError:
            return {"content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"}
    return await _write(
        api,
        args,
        "DELETE",
        path,
        {},
        loss=f"Deletes session file {file_id} and its stored bytes.",
    )


async def _session_workspace(api: _Api, args: dict[str, Any]) -> Any:
    action = _action(
        args, ("list", "read", "search", "changes", "diff", "write", "edit", "delete", "shell")
    )
    session_id = _sid(args)
    environment_id = _env_id(args)
    root = _session(session_id, "resources", "environments", environment_id)
    relative = _optional_str(args.get("path"), "path")
    base = args.get("base")
    if base not in {None, "workspace", "host"}:
        raise InvalidArgument("base must be workspace or host", "base", "workspace or host")
    query: dict[str, Any] = {"base": base if base == "host" else None}
    if action in {"list", "read"}:
        kind = "filesystem"
        if action == "read" and not relative:
            raise InvalidArgument("read needs path", "path", _PATH_FORMAT)
        target = relative if action == "read" or relative else None
        return await _read(api, "GET", _with_query(_joined(f"{root}/{kind}", target), query))
    if action == "search":
        return await _read(
            api,
            "GET",
            _with_query(
                _joined(f"{root}/search", relative),
                {**query, "q": _nonempty(args, "q")},
            ),
        )
    if action == "changes":
        return await _read(api, "GET", _with_query(f"{root}/changes", query))
    if action == "diff":
        if not relative:
            raise InvalidArgument("diff needs path", "path", _PATH_FORMAT)
        return await _read(api, "GET", _with_query(_joined(f"{root}/diff", relative), query))
    if action == "shell":
        body: dict[str, Any] = {"command": _nonempty(args, "command")}
        if "timeout" in args and args.get("timeout") is not None:
            timeout = args.get("timeout")
            if isinstance(timeout, bool) or not isinstance(timeout, int | float):
                raise InvalidArgument("timeout must be a number", "timeout", "a number of seconds")
            body["timeout"] = timeout
        return await _write(
            api,
            args,
            "POST",
            f"{root}/shell",
            body,
            extra={
                "effect": (
                    "Runs this command in the session environment as the owner. "
                    "There is no approval gate."
                )
            },
        )
    if not relative:
        raise InvalidArgument(f"{action} needs path", "path", _PATH_FORMAT)
    target = _joined(f"{root}/filesystem", relative)
    if action == "write":
        return await _write(
            api,
            args,
            "PUT",
            target,
            {"content": _require_present_str(args.get("content"), "content")},
            extra={"effect": f"Replaces the file at {relative} in environment {environment_id}."},
        )
    if action == "edit":
        return await _write(
            api,
            args,
            "PATCH",
            target,
            {
                "old_text": _require_present_str(args.get("old_text"), "old_text"),
                "new_text": _require_present_str(args.get("new_text"), "new_text"),
            },
            extra={"effect": f"Replaces old_text with new_text in {relative}."},
        )
    return await _write(
        api,
        args,
        "DELETE",
        target,
        {},
        loss=(
            f"Deletes {relative} in environment {environment_id}. "
            "A directory delete removes everything under that path."
        ),
    )


async def _session_github(api: _Api, args: dict[str, Any]) -> Any:
    action = _action(args, ("info", "ci", "changes", "diff", "attach_pr", "preferences"))
    session_id = _sid(args)
    pr_url = _optional_str(args.get("pr_url"), "pr_url")
    if action == "info":
        return await _read(
            api,
            "GET",
            _with_query(_session(session_id, "resources", "github"), {"pr_url": pr_url}),
        )
    if action == "ci":
        return await _read(
            api,
            "GET",
            _with_query(_session(session_id, "resources", "github", "ci"), {"pr_url": pr_url}),
        )
    if action == "changes":
        return await _read(
            api,
            "GET",
            _with_query(
                _session(session_id, "resources", "github", "changes"), {"pr_url": pr_url}
            ),
        )
    if action == "diff":
        path = _session(session_id, "resources", "github", "diff")
        relative = _optional_str(args.get("path"), "path")
        return await _read(api, "GET", _with_query(_joined(path, relative), {"pr_url": pr_url}))
    if action == "attach_pr":
        # The REST route (and the runner behind it) accepts attach or remove
        # only; refuse anything else before building the body or the preview.
        pr_action = args.get("pr_action")
        if pr_action is None:
            pr_action = "attach"
        if pr_action not in _PR_ACTIONS:
            raise InvalidArgument(
                "invalid arguments for session_github: pr_action must be attach or remove",
                "pr_action",
                "attach or remove",
                code="invalid_arguments",
            )
        body: dict[str, Any] = {"url": _nonempty(args, "url"), "action": pr_action}
        effect = (
            "Attaches or updates the pull request recorded for this session."
            if pr_action == "attach"
            else "Removes the pull request recorded for this session."
        )
        return await _write(
            api,
            args,
            "POST",
            _session(session_id, "resources", "github", "prs"),
            body,
            extra={"effect": effect},
        )
    body = {}
    account = _optional_str(args.get("account"), "account")
    remote = _optional_str(args.get("remote"), "remote")
    if account is not None:
        body["account"] = account
    if remote is not None:
        body["remote"] = remote
    if pr_url:
        body["pr_url"] = pr_url
    if not body:
        raise InvalidArgument(
            "preferences needs account, remote, or pr_url",
            "account, remote, or pr_url",
            "a string",
        )
    return await _write(
        api,
        args,
        "POST",
        _session(session_id, "resources", "github", "preferences"),
        body,
        extra={"effect": "Saves the GitHub account or base selection for this workspace."},
    )


async def _manage_session(api: _Api, args: dict[str, Any]) -> Any:
    action = _action(
        args, ("update", "fork", "delete", "children", "agent", "labels", "reset_model")
    )
    session_id = _sid(args)
    if action == "children":
        limit = args.get("limit")
        return await _read(
            api,
            "GET",
            _with_query(
                _session(session_id, "child_sessions"),
                {"limit": None if limit is None else _int(limit, "limit")},
            ),
        )
    if action == "agent":
        return await _read(api, "GET", _session(session_id, "agent"))
    if action == "labels":
        return await _read(api, "GET", _session(session_id, "labels"))
    if action == "reset_model":
        expected = _nonempty(args, "expected_model_override")
        return await _write(
            api,
            args,
            "POST",
            _session(session_id, "model-override", "reset"),
            {"expected_model_override": expected},
            extra={
                "effect": (
                    f"Clears model override {expected!r} only while that selection is still "
                    "current. A newer selection is left in place."
                )
            },
        )
    if action == "fork":
        body: dict[str, Any] = {}
        title = _optional_str(args.get("title"), "title")
        agent_id = _optional_str(args.get("agent_id"), "agent_id")
        host_type = args.get("host_type")
        if title:
            body["title"] = title
        if agent_id:
            body["agent_id"] = agent_id
        if host_type is not None:
            if host_type not in {"external", "managed"}:
                raise InvalidArgument(
                    "host_type must be external or managed", "host_type", "external or managed"
                )
            body["host_type"] = host_type
        return await _write(
            api,
            args,
            "POST",
            _session(session_id, "fork"),
            body,
            extra={
                "effect": (
                    "Creates a new session with a copy of this session's items and a cloned "
                    "agent. The source session stays."
                )
            },
        )
    if action == "delete":
        delete_branch = _optional_flag(args, "delete_branch")
        loss = (
            f"Deletes session {session_id}: its conversation, items, session files, and "
            "runner resources."
        )
        if delete_branch:
            loss += " delete_branch also removes the server-created worktree and its branch."
        path = _with_query(_session_path(session_id), {"delete_branch": delete_branch})
        return await _write(api, args, "DELETE", path, {}, loss=loss)
    body = _session_patch(args)
    if not body:
        raise InvalidArgument(
            "update needs title, archived, project_id, labels, model_override, "
            "reasoning_effort, workspace, or host_id",
            "at least one of these fields",
            "its new value",
        )
    return await _write(
        api,
        args,
        "PATCH",
        _session_path(session_id),
        body,
        extra={
            "effect": (
                "Patches this session. labels merge; omitted fields stay as they are. "
                "workspace and host_id rebind an idle session, update its composer "
                "working directory, and clear a stale runner so the next message "
                "launches on the new host and path."
            )
        },
    )


def _session_patch(args: Mapping[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if "title" in args and args.get("title") is not None:
        body["title"] = _nonempty(args, "title")
    if "project_id" in args:
        project_id = args.get("project_id")
        if not isinstance(project_id, str):
            raise InvalidArgument("project_id must be a string", "project_id")
        body["project_id"] = project_id
    if "archived" in args and args.get("archived") is not None:
        body["archived"] = _flag(args.get("archived"), "archived")
    if "labels" in args and args.get("labels") is not None:
        body["labels"] = _string_map(args.get("labels"), "labels")
    if "model_override" in args and args.get("model_override") is not None:
        body["model_override"] = _nonempty(args, "model_override")
    if "reasoning_effort" in args and args.get("reasoning_effort") is not None:
        effort = args.get("reasoning_effort")
        if not isinstance(effort, str):
            raise InvalidArgument(
                "reasoning_effort must be a string", "reasoning_effort", "a string such as high"
            )
        # The route clears only on a lower-case word, so empty becomes one.
        effort = effort.strip() or "default"
        clears = effort.lower() in EFFORT_CLEAR_VALUES
        body["reasoning_effort"] = effort.lower() if clears else effort
    if "workspace" in args and args.get("workspace") is not None:
        body["workspace"] = _nonempty(args, "workspace")
    if "host_id" in args and args.get("host_id") is not None:
        body["host_id"] = _nonempty(args, "host_id")
    return body


async def _session_comments(api: _Api, args: dict[str, Any]) -> Any:
    action = _action(args, ("list", "add", "update", "delete", "send"))
    session_id = _sid(args)
    if action == "list":
        return await _read(
            api,
            "GET",
            _with_query(
                _session(session_id, "comments"),
                {"path": _optional_str(args.get("path"), "path")},
            ),
        )
    if action == "add":
        body: dict[str, Any] = {
            "path": _nonempty(args, "path"),
            "body": _nonempty(args, "body"),
            "start_index": _int(args.get("start_index"), "start_index"),
            "end_index": _int(args.get("end_index"), "end_index"),
        }
        anchor = _optional_str(args.get("anchor_content"), "anchor_content")
        if anchor is not None:
            body["anchor_content"] = anchor
        return await _write(api, args, "POST", _session(session_id, "comments"), body)
    if action == "send":
        comment_ids = _string_list(args.get("comment_ids"), "comment_ids")
        if not comment_ids:
            raise InvalidArgument(
                "comment_ids is required", "comment_ids", "a non-empty list of strings"
            )
        body = {"comment_ids": comment_ids}
        instruction = _optional_str(args.get("instruction"), "instruction")
        if instruction:
            body["instruction"] = instruction
        return await _write(
            api,
            args,
            "POST",
            _session(session_id, "comments", "send"),
            body,
            extra={
                "effect": (
                    "Marks these comments addressed and returns formatted_message. "
                    "Does not post a turn. Pass formatted_message to send_message to deliver it."
                )
            },
        )
    comment_id = _part(args, "comment_id")
    path = _session(session_id, "comments", comment_id)
    if action == "delete":
        return await _write(
            api,
            args,
            "DELETE",
            path,
            {},
            loss=f"Deletes comment {comment_id} on session {session_id}, including its body.",
        )
    body = {}
    if "body" in args and args.get("body") is not None:
        body["body"] = _nonempty(args, "body")
    if "status" in args and args.get("status") is not None:
        body["status"] = _nonempty(args, "status")
    if not body:
        raise InvalidArgument("update needs body or status", "body or status", "a string")
    return await _write(api, args, "PATCH", path, body)


async def _host_fs(api: _Api, args: dict[str, Any]) -> Any:
    action = _action(args, ("list", "worktrees", "mkdir"))
    host_id = _part(args, "host_id")
    root = f"/v1/hosts/{quote(host_id, safe='')}"
    if action == "worktrees":
        host_path = _check_fs_path(_nonempty(args, "path"))
        return await _read(api, "GET", _with_query(f"{root}/worktrees", {"path": host_path}))
    relative = _optional_str(args.get("path"), "path")
    if relative is not None:
        relative = _check_fs_path(relative)
    if action == "list":
        return await _read(api, "GET", _joined(f"{root}/filesystem", relative))
    if not relative:
        raise InvalidArgument("mkdir needs path", "path", _PATH_FORMAT)
    return await _write(
        api,
        args,
        "POST",
        f"{root}/directories",
        {"path": relative},
        extra={"effect": f"Creates directory {relative} on host {host_id}."},
    )


async def _project(api: _Api, args: dict[str, Any]) -> Any:
    action = _action(args, ("get", "create", "update", "delete", "order", "usage"))
    if action == "usage":
        return await _read(api, "GET", "/v1/usage")
    if action == "order" and "ordered_project_ids" not in args:
        return await _read(api, "GET", "/v1/projects/order")
    if action == "order":
        ids = args.get("ordered_project_ids")
        if ids is not None:
            ids = _string_list(ids, "ordered_project_ids")
        return await _write(
            api,
            args,
            "PUT",
            "/v1/projects/order",
            {"ordered_project_ids": ids},
            extra={
                "effect": (
                    "Saves this project order. null selects alphabetical mode and keeps "
                    "the remembered ids."
                )
            },
        )
    if action == "create":
        body: dict[str, Any] = {"name": _nonempty(args, "name")}
        if "config" in args and args.get("config") is not None:
            body["config"] = _object(args, "config")
        return await _write(api, args, "POST", "/v1/projects", body)
    project_id = _part(args, "project_id")
    path = f"/v1/projects/{quote(project_id, safe='')}"
    if action == "get":
        return await _read(api, "GET", path)
    if action == "delete":
        return await _write(
            api,
            args,
            "DELETE",
            path,
            {},
            loss=(
                f"Deletes project {project_id}. Member sessions are not deleted; "
                "they stay unfiled."
            ),
        )
    body = {}
    if "name" in args and args.get("name") is not None:
        body["name"] = _nonempty(args, "name")
    if "config" in args and args.get("config") is not None:
        body["config"] = _object(args, "config")
    if not body:
        raise InvalidArgument("update needs name or config", "name or config", "its new value")
    return await _write(api, args, "PATCH", path, body)


async def _policy(api: _Api, args: dict[str, Any]) -> Any:
    action = _action(args, ("list", "get", "create", "update", "delete", "evaluate", "registry"))
    if action == "registry":
        return await _read(api, "GET", "/v1/policy-registry")
    scope = args.get("scope") or "session"
    if scope not in {"session", "global"}:
        raise InvalidArgument("scope must be session or global", "scope", "session or global")
    if action == "evaluate" and scope != "session":
        raise InvalidArgument(
            "evaluate is per session; there is no global evaluate route", "scope", "session"
        )
    session_id = _sid(args) if scope == "session" else None
    collection = _session(session_id, "policies") if session_id is not None else "/v1/policies"
    if action == "list":
        return await _read(api, "GET", collection)
    if action == "evaluate":
        event = _object(args, "event")
        return await _write(
            api,
            args,
            "POST",
            f"{collection}/evaluate",
            {"event": event},
            extra={
                "effect": (
                    "Evaluates policies for this session. A policy can rewrite the event content."
                )
            },
        )
    if action == "create":
        policy_type = args.get("type")
        if policy_type not in {"python", "url"}:
            raise InvalidArgument("type must be python or url", "type", "python or url")
        body: dict[str, Any] = {
            "name": _nonempty(args, "name"),
            "type": policy_type,
            "handler": _nonempty(args, "handler"),
        }
        if "factory_params" in args and args.get("factory_params") is not None:
            body["factory_params"] = _object(args, "factory_params")
        where = "this session" if scope == "session" else "every session"
        return await _write(
            api,
            args,
            "POST",
            collection,
            body,
            extra={
                "effect": (
                    f"Creates a {scope} policy that applies to {where}. "
                    "Global policies must be type python and a registry handler."
                )
            },
        )
    policy_id = _part(args, "policy_id")
    path = f"{collection}/{quote(policy_id, safe='')}"
    if action == "get":
        return await _read(api, "GET", path)
    if action == "delete":
        if scope == "session":
            loss = (
                f"Deletes session policy {policy_id} on session {session_id}. "
                "That gate stops applying to the session."
            )
        else:
            loss = (
                f"Deletes global default policy {policy_id}. "
                "Every session stops receiving that default."
            )
        return await _write(api, args, "DELETE", path, {}, loss=loss)
    body = {}
    if "name" in args and args.get("name") is not None:
        body["name"] = _nonempty(args, "name")
    if "handler" in args and args.get("handler") is not None:
        body["handler"] = _nonempty(args, "handler")
    if "enabled" in args and args.get("enabled") is not None:
        body["enabled"] = _flag(args.get("enabled"), "enabled")
    if not body:
        raise InvalidArgument(
            "update needs name, handler, or enabled", "name, handler, or enabled", "its new value"
        )
    return await _write(
        api,
        args,
        "PATCH",
        path,
        body,
        extra={"effect": f"Updates {scope} policy {policy_id}. type cannot be changed."},
    )


def _mcp_body(args: Mapping[str, Any]) -> dict[str, Any]:
    transport = args.get("transport")
    if transport not in {"http", "stdio"}:
        raise InvalidArgument("transport must be http or stdio", "transport", "http or stdio")
    body: dict[str, Any] = {"name": _nonempty(args, "name"), "transport": transport}
    description = _optional_str(args.get("description"), "description")
    if description:
        body["description"] = description
    if transport == "http":
        body["url"] = _nonempty(args, "url")
    else:
        body["command"] = _nonempty(args, "command")
        if "args" in args and args.get("args") is not None:
            body["args"] = _string_list(args.get("args"), "args")
    return body


async def _session_mcp(api: _Api, args: dict[str, Any]) -> Any:
    action = _action(args, ("list", "create", "update", "delete"))
    session_id = _sid(args)
    collection = _session(session_id, "agent", "mcp-servers")
    if action == "list":
        return await _read(api, "GET", collection)
    if action == "create":
        body = _mcp_body(args)
        return await _write(
            api,
            args,
            "POST",
            collection,
            body,
            extra={"effect": f"Adds MCP server {body['name']} to this session's agent bundle."},
        )
    name = _require_id(_nonempty(args, "name"), "name")
    path = _session(session_id, "agent", "mcp-servers", name)
    if action == "delete":
        return await _write(
            api,
            args,
            "DELETE",
            path,
            {},
            loss=(
                f"Removes MCP server {name} from the session agent bundle. "
                "The agent loses that server's tools."
            ),
        )
    return await _write(
        api,
        args,
        "PUT",
        path,
        _mcp_body(args),
        extra={"effect": f"Replaces MCP server {name} on this session's agent bundle."},
    )


async def _list_skills(api: _Api, args: dict[str, Any]) -> Any:
    return await _read(
        api,
        "GET",
        _with_query(
            "/v1/skills",
            {
                "session_id": _optional_str(args.get("session_id"), "session_id"),
                "host_id": _optional_str(args.get("host_id"), "host_id"),
                "harness": _optional_str(args.get("harness"), "harness"),
                "path": _optional_str(args.get("path"), "path"),
            },
        ),
    )


async def _list_extensions(api: _Api, args: dict[str, Any]) -> Any:
    del args
    return await _read(api, "GET", "/v1/extensions")


async def _get_extension(api: _Api, args: dict[str, Any]) -> Any:
    extension_id = _require_id(_nonempty(args, "extension_id"), "extension_id")
    return await _read(api, "GET", f"/v1/extensions/{quote(extension_id, safe='')}")


async def _session_access(api: _Api, args: dict[str, Any]) -> Any:
    action = _action(args, ("list", "owner", "grant", "revoke"))
    session_id = _sid(args)
    if action == "list":
        return await _read(api, "GET", _session(session_id, "permissions"))
    if action == "owner":
        return await _read(api, "GET", _session(session_id, "owner"))
    user_id = _require_id(_nonempty(args, "user_id"), "user_id")
    if action == "revoke":
        return await _write(
            api,
            args,
            "DELETE",
            _session(session_id, "permissions", user_id),
            {},
            loss=(
                f"Revokes {user_id}'s grant on session {session_id}. "
                "That user loses the access level they had."
            ),
        )
    level = _int(args.get("level"), "level")
    if level < 1 or level > 3:
        raise InvalidArgument(
            "level must be an integer from 1 to 3", "level", "an integer from 1 to 3"
        )
    return await _write(
        api,
        args,
        "PUT",
        _session(session_id, "permissions"),
        {"user_id": user_id, "level": level},
        extra={"effect": f"Grants {user_id} level {level} on session {session_id}."},
    )


async def _sharing(api: _Api, args: dict[str, Any]) -> Any:
    action = _action(args, ("get", "set"))
    if action == "get":
        return await _read(api, "GET", "/v1/sharing")
    body: dict[str, Any] = {}
    if "sharing_mode" in args and args.get("sharing_mode") is not None:
        body["sharing_mode"] = _nonempty(args, "sharing_mode")
    if "public_sharing" in args and args.get("public_sharing") is not None:
        body["public_sharing"] = _flag(args.get("public_sharing"), "public_sharing")
    for name in ("public_sharing_max_level", "default_public_sessions"):
        if name in args and args.get(name) is not None:
            body[name] = _nonempty(args, name)
    if not body:
        raise InvalidArgument(
            "set needs a sharing field",
            "sharing_mode, public_sharing, public_sharing_max_level, or default_public_sessions",
            "its new value",
        )
    return await _write(
        api,
        args,
        "PUT",
        "/v1/sharing",
        body,
        extra={"effect": "Changes server sharing settings for later sessions."},
    )


AUTOMATION_TOOL_NAMES = frozenset(tool["name"] for tool in automation_tool_definitions())
# Actions POST .../resources/github/prs accepts (routes_resources.py github prs
# route; the runner answers "Expected attach or remove").
_PR_ACTIONS = ("attach", "remove")
# MCP argument name -> REST body field. The REST route validates every value.
_AUTOMATION_BODY_FIELDS = {
    "name": "name",
    "prompt": "prompt",
    "rrule": "rrule",
    "timezone": "timezone",
    "model": "model_override",
    "reasoning_effort": "reasoning_effort",
    "permission_mode": "permission_mode",
    "mcp_services": "mcp_services",
    "max_cost_usd": "max_cost_usd",
    "workspace": "workspace",
    "host_id": "host_id",
    "execution_target": "execution_target",
    "overlap_mode": "overlap_mode",
    "max_retries": "max_retries",
    "notifications": "notifications",
    "project_id": "project_id",
    "state": "state",
}
_AUTOMATION_COMPACT_FIELDS = (
    "id",
    "name",
    "state",
    "rrule",
    "timezone",
    "agent_id",
    "project_id",
    "next_run_at",
    "last_run_at",
    "last_run_status",
    "viewer_role",
)


def _automation_args(name: str, args: Mapping[str, Any]) -> None:
    """Refuse arguments outside the tool schema before any request is made.

    Delegates to the central validator every tool now runs in ``_perform_call``;
    kept so a direct handler call is checked the same way.
    """
    validate_tool_arguments(name, args)


def _automation_path(args: Mapping[str, Any], *parts: str) -> str:
    path = f"/v1/scheduled-tasks/{quote(_part(args, 'automation_id'), safe='')}"
    return "/".join((path, *parts))


def _automation_body(args: Mapping[str, Any]) -> dict[str, Any]:
    """Copy only the passed fields, null included, under their REST names."""
    return {field: args[arg] for arg, field in _AUTOMATION_BODY_FIELDS.items() if arg in args}


async def _automation_agent(api: _Api, args: Mapping[str, Any], tool: str) -> str | None:
    if args.get("agent_id") is None and args.get("agent_name") is None:
        return None
    # Only the agent fields: the automation's own name must not select an agent.
    picked = {key: args.get(key) for key in ("agent_id", "agent_name")}
    if not _optional_str(picked["agent_id"], "agent_id") and not _optional_str(
        picked["agent_name"], "agent_name"
    ):
        raise InvalidArgument(f"{tool} needs agent_id or agent_name", "agent_id")
    return await _resolve_agent_id(api, picked)


async def _automation_probe(api: _Api, args: Mapping[str, Any], path: str | None) -> Any:
    """Before a preview, read through REST so it meets the write's scope refusal and owner check.

    ``path`` names the task to read; ``None`` reads the caller's list instead.
    A task the caller only views answers like the owner-only write route: 404.
    """
    if args.get("confirm") is True:
        return None
    if path is None:
        return await _read(api, "GET", "/v1/scheduled-tasks")
    task = await _read(api, "GET", path)
    if not isinstance(task, dict) or task.get("viewer_role") != "owner":
        raise ToolFailure("Scheduled task not found", code="not_found", http_status=404)
    return task


async def _automation_create(api: _Api, args: dict[str, Any]) -> Any:
    _automation_args("automation_create", args)
    await _automation_probe(api, args, None)
    agent_id = await _automation_agent(api, args, "automation_create")
    if agent_id is None:
        raise InvalidArgument("automation_create needs agent_id or agent_name", "agent_id")
    body = {**_automation_body(args), "agent_id": agent_id}
    return await _write(
        api,
        args,
        "POST",
        "/v1/scheduled-tasks",
        body,
        extra={"effect": "Creates an active automation. Each run starts a new top-level session."},
    )


async def _automation_list(api: _Api, args: dict[str, Any]) -> Any:
    _automation_args("automation_list", args)
    kind = args.get("kind")
    if kind not in {None, "automation", "all"}:
        raise InvalidArgument("kind must be automation or all", "kind", "automation or all")
    project_id = _optional_str(args.get("project_id"), "project_id")
    name_contains = _optional_str(args.get("name_contains"), "name_contains")
    payload = await _read(api, "GET", _with_query("/v1/scheduled-tasks", {"kind": kind}))
    tasks = payload.get("scheduled_tasks") if isinstance(payload, dict) else None
    rows = [
        {field: task.get(field) for field in _AUTOMATION_COMPACT_FIELDS}
        for task in tasks or []
        if isinstance(task, dict)
    ]
    if project_id is not None:
        rows = [row for row in rows if (row["project_id"] or "") == project_id]
    if name_contains:
        wanted = name_contains.casefold()
        rows = [row for row in rows if wanted in str(row["name"] or "").casefold()]
    return {"automations": rows}


async def _automation_get(api: _Api, args: dict[str, Any]) -> Any:
    _automation_args("automation_get", args)
    return await _read(api, "GET", _automation_path(args))


async def _automation_update(api: _Api, args: dict[str, Any]) -> Any:
    _automation_args("automation_update", args)
    path = _automation_path(args)
    body = _automation_body(args)
    pause = _optional_flag(args, "pause")
    resume = _optional_flag(args, "resume")
    if pause and resume:
        raise InvalidArgument(
            "pass pause or resume, not both", "pause or resume", "true, not both"
        )
    toggled = "paused" if pause else "active" if resume else None
    if toggled is not None:
        if "state" in body and body["state"] != toggled:
            raise InvalidArgument(
                f"state {body['state']!r} disagrees with pause/resume",
                "state",
                f"{toggled}, or omit it",
            )
        body["state"] = toggled
    await _automation_probe(api, args, path)
    agent_id = await _automation_agent(api, args, "automation_update")
    if agent_id is not None:
        body["agent_id"] = agent_id
    if not body:
        raise InvalidArgument(
            "automation_update needs a field to change, pause, or resume",
            "at least one field, pause, or resume",
            "its new value",
        )
    return await _write(
        api,
        args,
        "PATCH",
        path,
        body,
        extra={"effect": "Patches this automation. Omitted fields stay as they are."},
    )


async def _automation_delete(api: _Api, args: dict[str, Any]) -> Any:
    _automation_args("automation_delete", args)
    path = _automation_path(args)
    loss: str | None = None
    task = await _automation_probe(api, args, path)
    if task is not None:
        loss = (
            f"Deletes automation {task.get('name')!r} ({args['automation_id']}) and its run "
            "history. Sessions created by its runs stay."
        )
    return await _write(api, args, "DELETE", path, {}, loss=loss)


async def _automation_run_now(api: _Api, args: dict[str, Any]) -> Any:
    _automation_args("automation_run_now", args)
    await _automation_probe(api, args, _automation_path(args))
    return await _write(
        api,
        args,
        "POST",
        _automation_path(args, "run"),
        {},
        extra={"effect": "Starts a run now in a new top-level session, even when paused."},
    )


async def _automation_runs_list(api: _Api, args: dict[str, Any]) -> Any:
    _automation_args("automation_runs_list", args)
    limit = _optional_int(args.get("limit"), "limit", 1, 100) or 20
    after = _optional_str(args.get("after"), "after")
    return await _read(
        api, "GET", _with_query(_automation_path(args, "runs"), {"limit": limit, "after": after})
    )


_HANDLERS: dict[str, _Handler] = {
    "get_elicitation": _get_elicitation,
    "answer_elicitation": _answer_elicitation,
    "approvals_pending": _approvals_pending,
    "bot_push_deliveries": _bot_push_deliveries,
    "bot_push_retry": _bot_push_retry,
    "bot_push_rotate_secret": _bot_push_rotate_secret,
    # New split tool names — each enforces its own action set before dispatch.
    "session_files_read": _restrict_actions(("list", "get", "content"), _session_files),
    "session_file_delete": _fixed("delete", _session_files),
    "session_workspace_read": _restrict_actions(
        ("list", "read", "search", "changes", "diff"), _session_workspace
    ),
    "session_workspace_write": _restrict_actions(
        ("write", "edit", "delete", "shell"), _session_workspace
    ),
    "session_github_read": _restrict_actions(("info", "ci", "changes", "diff"), _session_github),
    "session_github_write": _restrict_actions(("attach_pr", "preferences"), _session_github),
    "manage_session_read": _restrict_actions(("children", "agent", "labels"), _manage_session),
    "manage_session_write": _restrict_actions(
        ("update", "fork", "delete", "reset_model"), _manage_session
    ),
    "session_comments_list": _fixed("list", _session_comments),
    "session_comments_write": _restrict_actions(
        ("add", "update", "delete", "send"), _session_comments
    ),
    "host_fs_read": _restrict_actions(("list", "worktrees"), _host_fs),
    "host_fs_mkdir": _fixed("mkdir", _host_fs),
    "project_read": _restrict_actions(("get", "usage", "order"), _project),
    "project_write": _restrict_actions(("create", "update", "delete", "order"), _project),
    "policy_read": _restrict_actions(("list", "get", "registry"), _policy),
    "policy_write": _restrict_actions(("create", "update", "delete", "evaluate"), _policy),
    "session_mcp_list": _fixed("list", _session_mcp),
    "session_mcp_write": _restrict_actions(("create", "update", "delete"), _session_mcp),
    "list_skills": _list_skills,
    "list_extensions": _list_extensions,
    "get_extension": _get_extension,
    "session_access_read": _restrict_actions(("list", "owner"), _session_access),
    "session_access_write": _restrict_actions(("grant", "revoke"), _session_access),
    "sharing_get": _fixed("get", _sharing),
    "sharing_set": _fixed("set", _sharing),
    # Backward-compat aliases (callable but not advertised)
    "session_files": _session_files,
    "session_workspace": _session_workspace,
    "session_github": _session_github,
    "manage_session": _manage_session,
    "session_comments": _session_comments,
    "host_fs": _host_fs,
    "project": _project,
    "policy": _policy,
    "session_mcp": _session_mcp,
    "session_access": _session_access,
    "sharing": _sharing,
    "automation_create": _automation_create,
    "automation_list": _automation_list,
    "automation_get": _automation_get,
    "automation_update": _automation_update,
    "automation_delete": _automation_delete,
    "automation_run_now": _automation_run_now,
    "automation_runs_list": _automation_runs_list,
}
