"""Answer a direct child session's elicitation through the resolve route."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

import httpx

from omnigent.util.http_retry import wait_out_rate_limits
from omnigent.util.uuid import normalize_uuid

_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ACTIONS = {"accept": "accept", "approve": "accept", "decline": "decline", "deny": "decline"}


def _error_code(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


async def execute_answer_child_tool(
    args: dict[str, Any], client: httpx.AsyncClient | None, caller_id: str | None
) -> str:
    """Resolve one elicitation of a direct child of *caller_id*.

    The server checks that the caller is the child's parent (``via_session``)
    and applies the approval policy: R3 is refused with ``policy_denied`` and
    a request already answered with ``already_resolved``.

    :param args: Tool arguments: ``session_id``, ``elicitation_id``,
        ``action``, optional ``feedback``.
    :param client: HTTP client for the Omnigent server.
    :param caller_id: The calling (parent) session id.
    :returns: Tool output JSON.
    """
    if client is None or caller_id is None:
        return json.dumps({"error": "sys_session_answer_child requires server access"})
    child = args.get("session_id")
    elicitation_id = args.get("elicitation_id")
    action = _ACTIONS.get(str(args.get("action")))
    if not isinstance(child, str) or not _ID_RE.fullmatch(child):
        return json.dumps({"error": "Provide the child session_id"})
    if not isinstance(elicitation_id, str) or not _ID_RE.fullmatch(elicitation_id):
        return json.dumps({"error": "Provide the elicitation_id"})
    if action is None:
        return json.dumps({"error": "action must be accept or decline"})
    try:
        info = await wait_out_rate_limits(lambda: client.get(f"/v1/sessions/{child}", timeout=30))
    except httpx.HTTPError:
        return json.dumps({"error": "Could not read the child session; nothing was answered"})
    if info.status_code != 200:
        return json.dumps({"error": "Child session not found"})
    snapshot = info.json() if info.content else {}
    parent = snapshot.get("parent_session_id") if isinstance(snapshot, dict) else None
    if not isinstance(parent, str) or normalize_uuid(parent) != normalize_uuid(caller_id):
        return json.dumps({"error": "Only a direct child session can be answered"})
    body: dict[str, Any] = {"action": action}
    feedback = args.get("feedback")
    if action == "decline" and isinstance(feedback, str) and feedback.strip():
        body["content"] = {"feedback": feedback.strip()[:1000]}
    path = (
        f"/v1/sessions/{child}/elicitations/{elicitation_id}/resolve"
        f"?via_session={quote(caller_id, safe='')}"
    )
    try:
        response = await client.post(path, json=body, timeout=60)
    except httpx.HTTPError:
        return json.dumps(
            {"error": "The answer could not be confirmed; check the child before retrying"}
        )
    if response.is_error:
        code = _error_code(response)
        return json.dumps(
            {
                "error": code or f"answer refused with HTTP {response.status_code}",
                "status": response.status_code,
            }
        )
    return json.dumps(
        {"ok": True, "session_id": child, "elicitation_id": elicitation_id, "action": action}
    )
