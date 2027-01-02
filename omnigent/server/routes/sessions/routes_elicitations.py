"""Elicitation routes: resolve and get elicitations."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from fastapi import (
    APIRouter,
    HTTPException,
    Request,
)
from starlette.responses import JSONResponse

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.routing import RunnerRouter
from omnigent.runtime import (
    pending_elicitations,
)
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.server import approval_gate
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_READ,
    AuthProvider,
)
from omnigent.server.preference_requests import read_preference_payload
from omnigent.server.routes._auth_helpers import (
    attribution_user as _attribution_user,
)
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._sessions.common import (
    _logger,
    get_server_runner_router,
    set_server_runner_router,
)
from omnigent.server.routes._sessions.helpers import (
    _apply_pending_policy_ask_writes,
)
from omnigent.server.routes._sessions.orchestration import (
    _agent_prompt_fingerprint,
    _resolve_elicitation,
)
from omnigent.server.schemas import (
    ElicitationResult,
)
from omnigent.server.session_live_state import settle_pending_count_writes
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.approval_store import PENDING_BOT, ApprovalStore, Escalation
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.uuid import normalize_uuid

# Level needed to view or answer an elicitation. Elicitations carry
# collaborative prompts (``AskUserQuestion``, plan review, MCP forms) as
# well as policy ASK gates, and the in-band ``approval`` session event
# resolves the same elicitations at the events route's edit bar — so the
# two paths must stay at the same level. Raising it to owner is a product
# decision that needs a "waiting for the owner" UI state first.
ELICITATION_RESOLVE_LEVEL: int = LEVEL_EDIT
CHILD_QUESTION_ANSWER_MAX_BYTES = 32 * 1024


@dataclass(frozen=True)
class _Answer:
    """Who may answer an elicitation, and how the answer is attributed.

    :param conversation: The session that owns the elicitation.
    :param decider: Audit identity: ``agent:<id>/<handle>``,
        ``session:<parent_id>``, or the user id.
    :param escalation: The ``pending_bot`` escalation behind the id, if any.
    :param store: Approval store holding *escalation*.
    :param restricted: True for bots and parent sessions, which may never
        approve an R3 call.
    :param fail_closed: True for parent sessions: with no parked tool call to
        classify, an accept is refused.
    """

    conversation: Conversation
    decider: str | None
    escalation: Escalation | None
    store: ApprovalStore | None
    restricted: bool
    fail_closed: bool = False


def register_elicitations_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the elicitations routes on router."""

    async def _authorize_answer(
        request: Request, session_id: str, elicitation_id: str, user_id: str | None
    ) -> _Answer:
        """Apply the session ACL, or the project-member ACL for bots (ADR-0012)."""
        store = approval_gate.store_for(conversation_store)
        escalation = (
            await asyncio.to_thread(store.get_escalation, elicitation_id)
            if store is not None
            else None
        )
        if escalation is not None and escalation.session_id != normalize_uuid(session_id):
            escalation = None
        if (
            escalation is not None
            and store is not None
            and not await approval_gate.expire_overdue(store, [escalation])
        ):
            # Overdue with nobody waiting (e.g. after a restart): now a timeout.
            escalation = await asyncio.to_thread(store.get_escalation, elicitation_id)
        account_id = approval_gate.caller_account_id(request)
        # Owner fallbacks have no escalation row. Session edit rights cannot authorize a bot.
        if account_id is not None and approval_gate.is_policy_owner_card(
            session_id, elicitation_id
        ):
            raise OmnigentError("Elicitation not found", code=ErrorCode.NOT_FOUND)
        member = None
        if account_id is not None and store is not None:
            project_id = (
                escalation.project_id
                if escalation is not None
                else await asyncio.to_thread(
                    approval_gate.session_project_id, conversation_store, session_id
                )
            )
            if project_id:
                member = await asyncio.to_thread(store.member_for_account, account_id, project_id)
            if escalation is not None and member is None:
                # A bot outside the project must not learn the request exists.
                raise OmnigentError("Elicitation not found", code=ErrorCode.NOT_FOUND)
        # Project membership answers escalations only; any other card (AskUserQuestion,
        # ExitPlanMode, a policy ASK) needs the caller's own session grant.
        if member is not None and escalation is not None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
            return _Answer(conv, approval_gate.agent_decider(member), escalation, store, True)
        access = await _require_access_and_level(
            user_id, session_id, ELICITATION_RESOLVE_LEVEL, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
        via_session = request.query_params.get("via_session")
        if via_session:
            if normalize_uuid(conv.parent_conversation_id) != normalize_uuid(via_session):
                raise OmnigentError(
                    "Only the direct parent session may answer this elicitation.",
                    code=ErrorCode.FORBIDDEN,
                )
            # The caller must also be able to drive the parent it claims to act for.
            await _require_access_and_level(
                user_id,
                via_session,
                ELICITATION_RESOLVE_LEVEL,
                permission_store,
                conversation_store,
            )
            return _Answer(conv, f"session:{via_session}", escalation, store, True, True)
        return _Answer(conv, user_id, escalation, store, account_id is not None)

    async def _reject_r3_answer(
        session_id: str, elicitation_id: str, *, fail_closed: bool
    ) -> None:
        """409 ``policy_denied`` unless the parked call is known not to be R3.

        With *fail_closed* (parent sessions), a card without a parked tool call
        or a known class cannot be accepted.
        """
        parked = _harness_parked_elicitations.get(elicitation_id)
        if parked is None or not parked.tool_name:
            if fail_closed:
                raise approval_gate.policy_denied("no parked tool call to check")
            return
        risk_class = await asyncio.to_thread(
            approval_gate.risk_class_for,
            conversation_store,
            session_id,
            parked.tool_name,
            parked.tool_input,
        )
        if risk_class is None:
            if fail_closed:
                raise approval_gate.policy_denied("the call's risk class is unknown")
            return
        approval_gate.require_r3_not_approved(risk_class, "accept")

    @router.get(
        "/approvals/pending",
        # Bot pull path for escalated approvals; hidden like the other elicitation routes.
        include_in_schema=False,
        response_model=None,
    )
    async def list_pending_approvals(request: Request) -> dict[str, Any]:
        """
        List escalated approvals waiting for a project member bot (ADR-0012).

        A bot sees the ``pending_bot`` requests of every project it is a
        member of. A human sees those of sessions they can read. The
        optional ``project_id`` query narrows the list; a project the bot
        is not a member of answers 404.

        :param request: The inbound request.
        :returns: ``{"data": [approval, ...]}``, oldest first.
        """
        user_id = _get_user_id(request, auth_provider)
        store = approval_gate.store_for(conversation_store)
        if store is None:
            return {"data": []}
        wanted = request.query_params.get("project_id") or None
        account_id = approval_gate.caller_account_id(request)
        if account_id is not None:
            projects = await asyncio.to_thread(store.member_project_ids, account_id)
            if wanted is not None:
                if wanted not in projects:
                    raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
                projects = [wanted]
            rows = await asyncio.to_thread(store.list_pending, projects)
            rows = await approval_gate.expire_overdue(store, rows)
        else:
            rows = []
            candidates = await asyncio.to_thread(store.list_pending_for_any_project, wanted)
            candidates = await approval_gate.expire_overdue(store, candidates)
            for row in candidates:
                try:
                    await _require_access_and_level(
                        user_id, row.session_id, LEVEL_READ, permission_store, conversation_store
                    )
                except OmnigentError:
                    continue
                rows.append(row)
        return {"data": [approval_gate.escalation_payload(row) for row in rows]}

    @router.post(
        "/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        # Internal elicitation flow — hidden from the public API reference.
        include_in_schema=False,
        status_code=202,
        # response_model=None: the body is a small acknowledgement
        # dict, not a domain model.
        response_model=None,
    )
    async def resolve_elicitation(
        request: Request,
        session_id: str,
        elicitation_id: str,
        body: ElicitationResult,
    ) -> dict[str, bool] | JSONResponse:
        """
        Resolve an outstanding elicitation by its URL (URL-based
        elicitation).

        The dedicated, RESTful counterpart to delivering a verdict
        via the ``type == "approval"`` event on
        ``POST /v1/sessions/{id}/events``. An elicitation request
        published in ``mode == "url"`` carries this endpoint's path
        as its ``params.url``; the client hits it directly with the
        MCP :class:`ElicitationResult` body instead of POSTing a
        generic approval event. The verdict routes through the
        shared :func:`_resolve_elicitation`, so resolution semantics
        are identical to the event path.

        The ``elicitation_id`` is taken from the URL rather than the
        body, so the unguessable id (``secrets.token_hex(16)``) is
        the capability scoping the resolution — combined with the
        :data:`ELICITATION_RESOLVE_LEVEL` gate below (edit, not owner:
        any collaborator who can drive the agent may answer it) and
        the server-side ownership check inside
        :func:`_resolve_elicitation`.

        :param request: The inbound request, used for identity
            extraction.
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param elicitation_id: Correlation id of the elicitation to
            resolve, e.g. ``"elicit_abc123"``. Taken from the URL
            path, not the body.
        :param body: The MCP-shaped verdict — ``action``
            (``"accept"`` / ``"decline"`` / ``"cancel"``) plus
            optional form ``content``.
        :returns: ``{"queued": False}`` — resolution is synchronous
            and persists no conversation item.
        A project member bot (ADR-0012) may answer any session in its
        project without a session grant. An escalated approval is resolved
        by compare-and-set: the first answer wins and later ones get 409
        ``already_resolved``. A bot or a parent session (``via_session``)
        can never approve an R3 call (409 ``policy_denied``).

        :raises OmnigentError: 404 if no session exists, or the caller is a
            bot outside the project of an escalated approval.
        """
        user_id = _get_user_id(request, auth_provider)
        answer = await _authorize_answer(request, session_id, elicitation_id, user_id)
        conv = answer.conversation
        _resolve_data = {"elicitation_id": elicitation_id, **body.model_dump(exclude_none=True)}
        if answer.escalation is not None:
            approval_gate.require_r3_not_approved(answer.escalation.risk_class, body.action)
            status = body.action if body.action in ("accept", "decline") else "cancel"
            claimed = await approval_gate.finalize(
                answer.store, answer.escalation, status=status, decided_by=answer.decider or "user"
            )
            if not claimed:
                raise approval_gate.already_resolved()
        elif answer.restricted and body.action == "accept":
            await _reject_r3_answer(session_id, elicitation_id, fail_closed=answer.fail_closed)
        agent_prompt_fingerprint = None
        if answer.escalation is None and approval_gate.caller_account_id(request) is not None:
            agent_prompt_fingerprint = _agent_prompt_fingerprint(session_id, elicitation_id)
            if agent_prompt_fingerprint is None:
                raise OmnigentError("Elicitation not found", code=ErrorCode.NOT_FOUND)
        resolution = await _resolve_elicitation(
            session_id,
            _resolve_data,
            runner_router,
            conversation_store,
            decided_by=answer.decider,
            agent_prompt_fingerprint=agent_prompt_fingerprint,
            resolved_by=_attribution_user(user_id),
        )
        if resolution == "in_flight":
            return {"queued": False, "already_answered": True}
        if resolution in ("stale", "expired"):
            return {"queued": False}
        await settle_pending_count_writes()
        # Apply any policy writes deferred by the relay tool-call ASK gate
        # (e.g. a cost-budget checkpoint) now that the verdict is in.
        await _apply_pending_policy_ask_writes(
            session_id, conv, conversation_store, agent_store, _resolve_data
        )
        return {"queued": False}

    @router.post("/sessions/{session_id}/child-question-answer", include_in_schema=False)
    async def answer_child_question_route(request: Request, session_id: str) -> dict[str, Any]:
        from omnigent.errors import ErrorCode, OmnigentError
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.child_questions import (
            answer_child_question,
            child_questions_enabled,
            disable_child_question,
        )
        from omnigent.server.routes._agent_origin import require_agent_origin

        user_id = _get_user_id(request, auth_provider)
        if auth_provider is not None and user_id is None:
            raise OmnigentError("Authentication required", code=ErrorCode.UNAUTHORIZED)
        caller = await asyncio.to_thread(
            require_agent_origin,
            request,
            action="Child question answers",
            owner=user_id or RESERVED_USER_LOCAL,
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=permission_store,
            required=True,
        )
        if caller is None or caller != session_id:
            raise OmnigentError("The caller must be the parent session.", code=ErrorCode.FORBIDDEN)
        from omnigent.server.routes._agent_origin import AgentOrigin

        origin = request.state.verified_agent_origin
        parent = origin.source if isinstance(origin, AgentOrigin) else None
        if parent is None:
            raise OmnigentError("The source session is unavailable.", code=ErrorCode.FORBIDDEN)
        payload = await read_preference_payload(
            request, CHILD_QUESTION_ANSWER_MAX_BYTES, action="Child question answer"
        )
        try:
            body = json.loads(payload)
        except (ValueError, RecursionError) as exc:
            raise HTTPException(422, "Invalid child question answer") from exc
        if not isinstance(body, dict):
            raise HTTPException(422, "Invalid child question answer")
        family = None
        child = None
        child_id = body.get("conversation_id")
        if isinstance(child_id, str):
            access = await _require_access_and_level(
                user_id,
                child_id,
                ELICITATION_RESOLVE_LEVEL,
                permission_store,
                conversation_store,
                label_keys=(),
                ancestry={parent.id: parent},
            )
            child = access.conversation
            if child is None:
                child = await asyncio.to_thread(
                    conversation_store.get_conversation, child_id, label_keys=()
                )
            if (
                child is None
                or child.parent_conversation_id != caller
                or child.root_conversation_id != parent.root_conversation_id
            ):
                raise OmnigentError(
                    "The caller must be the child's direct parent.", code=ErrorCode.FORBIDDEN
                )
            family = (child, parent)
        if not child_questions_enabled():
            return await disable_child_question(body)
        return await answer_child_question(
            caller,
            body,
            conversation_store,
            runner_router,
            family=family,
        )

    @router.get(
        "/sessions/{session_id}/elicitations/{elicitation_id}",
        # Internal elicitation flow — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def get_elicitation(
        request: Request,
        session_id: str,
        elicitation_id: str,
    ) -> dict[str, Any]:
        """
        Return the state of a pending elicitation as JSON.

        Used by the frontend's standalone approval page
        (``/approve/:sessionId/:elicitationId``) to fetch the
        elicitation prompt and render approve/reject controls.
        The payload is read from the in-memory
        :mod:`omnigent.runtime.pending_elicitations` index — no
        database persistence required.

        :param request: The inbound request, used for identity
            extraction.
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param elicitation_id: Correlation id of the elicitation,
            e.g. ``"elicit_abc123"``.
        :returns: JSON with ``status`` (``"pending"`` or
            ``"resolved"``), and when pending: ``message``,
            ``phase``, ``policy_name``, ``content_preview``. Native requests
            may include ``resolution`` (``"unanswered"`` or ``"confirmed"``)
            after clearing; absence alone does not prove native confirmation.
        :raises OmnigentError: 404 if the session does not exist.
        """
        user_id = _get_user_id(request, auth_provider)
        answer = await _authorize_answer(request, session_id, elicitation_id, user_id)
        if answer.escalation is not None:
            if answer.escalation.status != PENDING_BOT:
                return {"status": "resolved"}
            return {
                "status": "pending",
                "state": PENDING_BOT,
                "message": f"Approval requested for **{answer.escalation.tool_name}**",
                "phase": "pre_tool_use",
                "policy_name": "approval_policy",
                "approval": approval_gate.escalation_payload(answer.escalation),
            }

        found = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
        if found is None:
            resolution = pending_elicitations.native_resolution_for(session_id, elicitation_id)
            return {"status": "resolved", **({"resolution": resolution} if resolution else {})}

        if (
            approval_gate.caller_account_id(request) is not None
            and _agent_prompt_fingerprint(session_id, elicitation_id) is None
        ):
            raise OmnigentError("Elicitation not found", code=ErrorCode.NOT_FOUND)
        _conv_id, event = found
        params_value = event.get("params")
        params = params_value if isinstance(params_value, dict) else {}
        if params.get("target_session_id") not in (None, session_id):
            return {"status": "resolved"}
        return {
            "status": "pending",
            "message": params.get("message", "Approval required"),
            "phase": params.get("phase", ""),
            "policy_name": params.get("policy_name", ""),
            "content_preview": params.get("content_preview", ""),
            **{
                key: params[key]
                for key in ("native_delivery", "permission_directories", "file_edit")
                if key in params
            },
        }
