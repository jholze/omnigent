"""``outputSchema`` documents for the core, workspace, automation, and bot-push MCP tools.

Clients validate ``structuredContent`` against these schemas, error results
included, so ``anyOf`` lists every shape a tool can send: its own result, a
dry-run preview, the size-cap envelope, and the two error shapes. Only stable
fields are typed; further fields are allowed. The schemas are part of
``tools/list``, so they stay short.

Schemas are sent only for protocol 2025-06-18 and newer. The ``chat_*`` tools
keep theirs in ``mcp_chat_schemas``.
"""

from __future__ import annotations

from typing import Any

_Schema = dict[str, Any]


def _types(json_type: str, names: str) -> dict[str, _Schema]:
    """One ``{"type": json_type}`` property per space-separated name."""
    return {name: {"type": json_type} for name in names.split()}


def _nullable(json_type: str, names: str) -> dict[str, _Schema]:
    return {name: {"type": [json_type, "null"]} for name in names.split()}


def _object(properties: dict[str, _Schema], required: str) -> _Schema:
    return {"type": "object", "properties": properties, "required": required.split()}


def _array(items: _Schema) -> _Schema:
    return {"type": "array", "items": items}


# Shapes any tool can answer with instead of its own result.
_FAILURES = ("code message", "error", "truncated hint")
_PREVIEW = "dry_run method path body"


def _result(properties: dict[str, _Schema], *shapes: str, preview: bool = False) -> _Schema:
    """Root object schema; each of *shapes* names the keys one kind of result always has."""
    alternatives = (*shapes, *((_PREVIEW,) if preview else ()), *_FAILURES)
    return {
        "type": "object",
        "properties": properties,
        "anyOf": [{"required": keys.split()} for keys in alternatives],
    }


def _page(row: _Schema, *, cursors: bool = False) -> _Schema:
    properties: dict[str, _Schema] = {"data": _array(row)}
    if cursors:
        properties |= _types("boolean", "has_more") | _types("string", "first_id last_id")
    return _result(properties, "data has_more" if cursors else "data")


_SESSION = _object(
    _types(
        "string",
        "id status title agent_id agent_name project_id parent_session_id workspace host_id "
        "git_branch model_override reasoning_effort",
    )
    | _types("boolean", "stalled")
    | _types("array", "pending_elicitations"),
    "id status",
)
_ACKNOWLEDGED = _types("boolean", "queued")
_REPLAY = _types("boolean", "idempotent_replay")
_WATCHED = (
    _ACKNOWLEDGED
    | _types("string", "reply")
    | _nullable("string", "status end_reason")
    | _types("boolean", "timed_out")
    | _nullable("object", "needs_input")
    # A text, or the server's error object.
    | {"error": {}}
)
_AUTOMATION_ROW = _types("string", "id name state timezone agent_id viewer_role") | _nullable(
    "string", "rrule project_id next_run_at last_run_status"
)
_AUTOMATION = _AUTOMATION_ROW | _nullable("integer", "last_run_at")
# What a write needs back; automation_get types the full record.
_AUTOMATION_SAVED = _types("string", "id name state") | _nullable("string", "next_run_at")
_AUTOMATION_FULL = (
    _AUTOMATION
    | _types("string", "prompt")
    | _nullable("string", "model_override workspace host_id")
    | _nullable("number", "max_cost_usd")
)
_EXTENSION = _types("string", "id display_name version status")

OUTPUT_SCHEMAS: dict[str, _Schema] = {
    # core
    "health": _result(_types("string", "status"), "status"),
    "info": _result(
        _types("string", "server_version sharing_mode")
        | _types("boolean", "single_user accounts_enabled automations_enabled")
        | _types("array", "sandbox_providers")
        | _types("object", "features"),
        "server_version features",
    ),
    "list_agents": _page(
        _object(_types("string", "id name description harness"), "id name"), cursors=True
    ),
    "list_projects": _page(
        _object(_types("string", "id name workspace default_agent"), "id name"),
    ),
    "list_sessions": _page(
        _object(
            _types(
                "string",
                "id title status agent_name project_id reasoning_effort working_directory",
            )
            | _types("integer", "updated_at")
            | _types("boolean", "stalled"),
            "id",
        ),
        cursors=True,
    ),
    "get_session": _result(_SESSION["properties"], "id status"),
    "get_session_items": _page({"type": "object"}, cursors=True),
    "create_session": _result(
        {"session": _object(_types("string", "id status agent_id"), "id")} | _REPLAY,
        "session",
        preview=True,
    ),
    "send_message": _result(
        _WATCHED | _types("string", "item_id pending_id delivery") | _REPLAY,
        "queued",
        "reply status end_reason timed_out",
        preview=True,
    ),
    "interrupt_turn": _result(_ACKNOWLEDGED, "queued", preview=True),
    "stop_session": _result(_ACKNOWLEDGED, "queued", preview=True),
    "get_elicitation": _result(
        {"status": {"enum": ["pending", "resolved"]}}
        | _types("string", "message phase policy_name")
        | _types("object", "approval"),
        "status",
    ),
    "answer_elicitation": _result(_WATCHED, "queued", "reply timed_out", preview=True),
    "approvals_pending": _page(
        _object(
            _types(
                "string",
                "elicitation_id session_id project_id risk_class rule_id tool_name status",
            )
            | _types("integer", "created_at deadline_at"),
            "elicitation_id session_id",
        )
    ),
    # core, while mcp_feedback is on
    "send_feedback": _result(_types("string", "id") | _types("boolean", "recorded"), "recorded"),
    "feedback_digest": _result(
        _types("integer", "window_days generated_at total_signals")
        | {
            "groups": _array(
                _object(
                    _types("string", "tool kind rule fix_hint")
                    | _nullable("string", "error_code")
                    | _types("integer", "count weight first_seen last_seen")
                    | _types("array", "agents samples"),
                    "tool kind count fix_hint",
                )
            )
        },
        "groups",
    ),
    # workspace, discovery reads only
    "list_hosts": _result(
        {
            "hosts": _array(
                _object(
                    _types("string", "host_id name status sandbox_provider")
                    | _types("object", "configured_harnesses"),
                    "host_id status",
                )
            )
        },
        "hosts",
    ),
    "list_harnesses": _page(
        _object(_types("string", "id label") | _types("object", "capabilities"), "id label")
    ),
    "list_skills": _result(
        {"skills": _array(_object(_types("string", "name description"), "name"))}
        | {"warnings": _array({"type": "string"})},
        "skills",
    ),
    "list_extensions": _page(_object(_EXTENSION, "id")),
    "get_extension": _result(_EXTENSION | _types("array", "permissions pages"), "id version"),
    # automations
    "automation_create": _result(_AUTOMATION_SAVED | _REPLAY, "id state", preview=True),
    "automation_list": _result(
        {"automations": _array(_object(_AUTOMATION, "id name state"))}, "automations"
    ),
    "automation_get": _result(_AUTOMATION_FULL, "id state"),
    "automation_update": _result(_AUTOMATION_SAVED, "id state", preview=True),
    "automation_delete": _result(
        _types("boolean", "deleted") | _types("string", "id"), "deleted id", preview=True
    ),
    "automation_run_now": _result(
        _types("boolean", "triggered") | _types("string", "id run_id") | _REPLAY,
        "triggered id",
        preview=True,
    ),
    "automation_runs_list": _result(
        {
            "runs": _array(
                _object(
                    _types("string", "id status")
                    | _types("integer", "scheduled_at")
                    | _nullable("string", "conversation_id error_code error_detail")
                    | _nullable("integer", "finished_at"),
                    "id status",
                )
            )
        }
        | _nullable("string", "next_cursor"),
        "runs next_cursor",
    ),
    # bot_push
    "bot_push_deliveries": _page(
        _object(
            _types("string", "event_id account_id event_type status last_error_code")
            | _types("integer", "attempts last_http_code next_attempt_at"),
            "event_id status",
        )
    ),
    "bot_push_retry": _result(
        _types("string", "event_id status"), "event_id status", preview=True
    ),
    "bot_push_rotate_secret": _result(
        _types("string", "account_id signing_secret")
        | _types("integer", "signing_secret_version previous_valid_seconds"),
        "account_id signing_secret",
        preview=True,
    ),
}
