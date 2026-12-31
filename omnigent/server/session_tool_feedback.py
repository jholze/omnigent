"""Feedback from in-session agents: ``sys_send_feedback`` and ``intent`` on ``sys_*`` tools.

The session MCP proxy calls this for every ``tools/call`` of an in-session agent. An
``intent`` is taken out before a policy or the tool sees it, and kept only with a call
that failed. Behind :attr:`Feature.MCP_FEEDBACK`; rows go to ``mcp_tool_signals`` with
``source="sys_tool"``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Mapping
from typing import Any

from fastapi import Request
from fastapi.responses import Response

from omnigent.entities import Conversation
from omnigent.runner.mcp_execution_registry import RUNNER_MCP_EXECUTION_DETACHED_CODE
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.mcp_feedback import (
    PRINCIPAL_SESSION,
    SignalCaller,
    feedback_enabled,
    send_feedback,
    sys_tool_name,
    without_mcp_prefix,
    write_throttle,
)
from omnigent.server.mcp_feedback_digest import (
    maybe_deliver_digests,
    sys_error_signal,
    tool_error_text,
)
from omnigent.server.permissions import session_owner_id
from omnigent.stores import ConversationStore
from omnigent.stores.mcp_signal_store import SOURCE_SYS_TOOL
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.builtins.feedback import INTENT_ARG, INTENT_MAX_CHARS, SysSendFeedbackTool

_logger = logging.getLogger(__name__)

# Bound envelope parsing separately from inspecting already available runner text.
_MAX_ERROR_BODY_BYTES = 64 * 1024
_MAX_FEEDBACK_OUTPUT = 1024 * 1024


def is_feedback_tool(name: Any) -> bool:
    """Whether *name* is ``sys_send_feedback``, bare or with a harness's MCP prefix."""
    return isinstance(name, str) and without_mcp_prefix(name) == SysSendFeedbackTool.name()


def take_intent(params: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    """Split ``tools/call`` *params* into those without ``intent`` and the ``intent``.

    Only for ``sys_*`` tools Omnigent ships, and whatever the feature says: an agent may
    still see the argument for a while after the feature went off.
    """
    arguments = params.get("arguments")
    if not isinstance(arguments, dict) or INTENT_ARG not in arguments:
        return params, None
    if sys_tool_name(params.get("name")) is None:
        return params, None
    rest = {key: value for key, value in arguments.items() if key != INTENT_ARG}
    return {**params, "arguments": rest}, arguments[INTENT_ARG]


def intent_problem(intent: Any) -> str | None:
    """Why *intent* is refused, or ``None`` when it is absent or valid."""
    if intent is None or (isinstance(intent, str) and len(intent) <= INTENT_MAX_CHARS):
        return None
    return f"{INTENT_ARG} must be a string of at most {INTENT_MAX_CHARS} characters"


class SessionFeedback:
    """Stores what one in-session agent reports, with the server's own idea of who it is.

    :param app_state: The app's state, which holds the signal store and the feature flags.
    :param conversation: The calling session.
    """

    def __init__(
        self,
        app_state: Any,
        conversation: Conversation,
        conversation_store: ConversationStore,
        permission_store: PermissionStore | None,
        operation_id: str | None = None,
    ) -> None:
        self.report_started = False
        self._output_error: str | None = None
        self._operation_id = operation_id
        self._app_state = app_state
        self._conversation = conversation
        self._conversation_store = conversation_store
        self._permission_store = permission_store

    async def _caller(self) -> SignalCaller | None:
        """The session's agent and owner; ``None`` when the session has no owner."""
        if self._permission_store is None:
            owner: str | None = RESERVED_USER_LOCAL
        else:
            owner = await asyncio.to_thread(
                session_owner_id,
                self._conversation_store,
                self._permission_store,
                self._conversation,
            )
        if owner is None:
            return None
        return SignalCaller(PRINCIPAL_SESSION, owner, self._conversation.agent_id)

    async def send(
        self, arguments: dict[str, Any], actor: dict[str, str] | None
    ) -> dict[str, Any]:
        """Run ``sys_send_feedback``; an ``execute_tool`` of the session MCP proxy."""
        from omnigent.runner.tool_dispatch import builtin_tool_names
        from omnigent.server.mcp_endpoint import ToolFailure

        self.report_started = True
        del actor  # the session's owner owns the report, whoever's turn it is
        try:
            caller = await self._caller()
            if caller is None:
                return _failure("this session has no owner to keep feedback for")
            stored = await send_feedback(
                self._app_state,
                caller,
                arguments,
                known_tools=builtin_tool_names(),
                source=SOURCE_SYS_TOOL,
                operation_id=self._operation_id,
                session_id=self._conversation.id,
            )
        except ToolFailure as exc:
            return _failure(str(exc))
        except Exception:
            _logger.warning("session feedback: storing a report failed", exc_info=True)
            return _failure("the feedback could not be stored")
        maybe_deliver_digests(self._app_state)
        return {"result": {"output": json.dumps(stored)}}

    def inspect_output(self, response: Response, output: str | memoryview) -> None:
        """Keep large results' failure status without consuming a response stream."""
        body = getattr(response, "body", None)
        if body is not None and len(body) <= _MAX_ERROR_BODY_BYTES:
            return  # _response_error handles the entire envelope.
        if getattr(response, "mcp_failed", False) or len(output) > _MAX_FEEDBACK_OUTPUT:
            return
        if not feedback_enabled(self._app_state):
            return
        if isinstance(output, memoryview):
            # The relay validated this JSON string before forwarding it.
            output = json.loads(output.tobytes())
        self._output_error = "error" if output.startswith("Error: ") else tool_error_text(output)

    async def _failure_session_id(self, request: Request) -> str:
        from omnigent.runner.identity import MCP_FEEDBACK_SIDE_CHAT_HEADER
        from omnigent.server.mcp_identity import runner_authorized

        parent = self._conversation
        origin = request.headers.get(MCP_FEEDBACK_SIDE_CHAT_HEADER)
        if (
            not origin
            or len(origin) > 128
            or not runner_authorized(request, parent, bound_only=True)
        ):
            return parent.id
        from omnigent.harnesses.codex_native.side_chat import is_side_chat_child
        from omnigent.server.routes._sessions.orchestration import _codex_side_chat_thread_id

        try:
            child = await asyncio.to_thread(self._conversation_store.get_conversation, origin)
        except Exception:
            _logger.debug("session feedback: origin lookup failed", exc_info=True)
            return parent.id
        if (
            child is not None
            and not child.archived
            and child.parent_conversation_id == parent.id
            and _codex_side_chat_thread_id(child)
            and is_side_chat_child(child.labels)
        ):
            return child.id
        return parent.id

    async def record_failure(
        self, params: Mapping[str, Any], intent: str, response: Response, request: Request
    ) -> None:
        """Store *intent* with the call's error if *response* is one. Never raises.

        The digest finds failed calls without an ``intent`` in the session's history, so
        only these need a row. A repeated failure is stored at most once a minute.
        """
        try:
            tool = sys_tool_name(params.get("name"))
            error = self._output_error
            if error is None:
                error = _response_error(response, tool=tool)
            if tool is None or error is None or not feedback_enabled(self._app_state):
                return
            caller = await self._caller()
            if caller is None:
                return
            arguments = params.get("arguments")
            origin = await self._failure_session_id(request)
            signal = sys_error_signal(
                tool=tool,
                error=error,
                argument_values=arguments.values() if isinstance(arguments, dict) else (),
                owner_key=caller.owner_key,
                session_id=origin,
                agent_id=caller.account_id,
                created_at=int(time.time()),
                intent=intent,
            )
            key = (caller.owner_key, origin, signal.fingerprint)
            if not write_throttle(self._app_state).allow(key, signal.created_at):
                return
            await asyncio.to_thread(self._app_state.mcp_signal_store.record, signal)
            maybe_deliver_digests(self._app_state)
        except Exception:  # a signal must never change the tool result
            _logger.warning("session feedback: recording a failed call failed", exc_info=True)


def _failure(message: str) -> dict[str, Any]:
    return {"error": {"code": -32000, "message": message}}


def _response_error(response: Response, *, tool: str | None = None) -> str | None:
    """The error an in-session agent gets from a proxy *response*, or ``None``."""
    body = getattr(response, "body", None)
    if body is None or len(body) > _MAX_ERROR_BODY_BYTES:
        return "error" if getattr(response, "mcp_failed", False) else None
    payload = json.loads(bytes(body))
    error = payload.get("error")
    if isinstance(error, dict):
        # The runner reattaches and asks again, so the call has not failed yet.
        if error.get("code") == RUNNER_MCP_EXECUTION_DETACHED_CODE:
            return None
        return str(error.get("message") or "error")
    result = payload.get("result") or {}
    # Older runners supply no download status. File bytes cannot establish failure.
    if tool == "sys_files_download" and result.get("isError") is not True:
        return None
    content = result.get("content")
    if not isinstance(content, list):
        return None  # it waits for an approval
    text = "\n".join(str(block.get("text", "")) for block in content)
    # The runner's own form for a tool that raised.
    if result.get("isError") is True or text.startswith("Error: "):
        return text or "error"
    return tool_error_text(text)
