"""``sys_send_feedback`` and the optional ``intent`` argument of ``sys_*`` tools.

In-session agents report friction with Omnigent's tools through both. The server
answers ``sys_send_feedback`` itself and takes ``intent`` out of a call before a policy
or the tool sees it. ``/mcp`` shares these schema parts for its own ``send_feedback``.
"""

from __future__ import annotations

import copy
from typing import Any

from omnigent.tools.base import Tool

INTENT_ARG = "intent"
INTENT_MAX_CHARS = 200
FEEDBACK_TEXT_MAX_CHARS = 2000
FEEDBACK_PER_DAY = 20
SEVERITIES = ("low", "medium", "high", "blocker")

_INTENT_PROPERTY = {
    "type": "string",
    "maxLength": INTENT_MAX_CHARS,
    "description": "Optional: why you call this, in one line.",
}


def schema_with_intent(schema: dict[str, Any]) -> dict[str, Any]:
    """A copy of the JSON object *schema* that also declares the optional ``intent``."""
    updated = copy.deepcopy(schema)
    updated.setdefault("properties", {}).setdefault(INTENT_ARG, dict(_INTENT_PROPERTY))
    return updated


def feedback_schema() -> dict[str, Any]:
    """The arguments of a feedback report, for ``/mcp`` and in-session agents alike."""
    text = {"type": "string", "maxLength": FEEDBACK_TEXT_MAX_CHARS}
    return {
        "type": "object",
        "properties": {
            "tool": {
                "type": "string",
                "maxLength": 64,
                "description": "Tool name, or general.",
            },
            "tried": {**text, "description": "What you were trying to do."},
            "happened": {**text, "description": "What actually happened."},
            "severity": {"type": "string", "enum": list(SEVERITIES)},
            "suggestion": {**text, "description": "What would fix it."},
        },
        "required": ["tool", "tried", "happened"],
        "additionalProperties": False,
    }


class SysSendFeedbackTool(Tool):
    """Report friction with an Omnigent tool. Answered by the server's session MCP proxy."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_send_feedback"``."""
        return "sys_send_feedback"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Report friction with an Omnigent tool so it gets fixed: unclear parameters, "
            "surprising defaults, errors. Not for problems with the user's own project. Your "
            "session is added for you. Leave out secrets and personal data. At most "
            f"{FEEDBACK_PER_DAY} a day."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": feedback_schema(),
            },
        }
