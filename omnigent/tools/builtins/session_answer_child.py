"""Tool for a lead session to answer its direct child's pending elicitation."""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool


class SysSessionAnswerChildTool(Tool):
    """Schema-only tool: answer an approval card of a direct child session.

    The runner proxies it to the elicitation resolve route with the caller as
    ``via_session``. The approval policy still applies: an R3 call can never
    be approved, and an escalation answered first by someone else is refused.
    """

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_session_answer_child"

    @classmethod
    def description(cls) -> str:
        """Return the LLM-facing description."""
        return (
            "Answer a pending approval or question (elicitation) of one of YOUR direct "
            "child sessions. Use sys_session_get_info on the child to find "
            "pending_elicitations ids. action is accept or decline. Calls the approval "
            "policy denies (destructive or production actions) cannot be accepted; a "
            "request another answerer already resolved returns already_resolved."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "session_id": {
                            "type": "string",
                            "description": "The direct child session that is waiting.",
                        },
                        "elicitation_id": {
                            "type": "string",
                            "description": "The pending elicitation id on that child.",
                        },
                        "action": {
                            "type": "string",
                            "enum": ["accept", "decline"],
                            "description": "accept approves; decline refuses.",
                        },
                        "feedback": {
                            "type": "string",
                            "description": "Optional reason shown to the child on decline.",
                            "maxLength": 1000,
                        },
                    },
                    "required": ["session_id", "elicitation_id", "action"],
                    "additionalProperties": False,
                },
            },
        }
