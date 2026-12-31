"""Shared world for the ADR-0012 server tests (approval gate and bot push).

One app (header auth, agent onboarding on), one owner project with a real
workspace directory, member bots with ``ogc_`` tokens, and a local mock
receiver reached through ``httpx.MockTransport``. Nothing contacts a real
webhook.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlChatAgentAccount
from omnigent.db.utils import get_or_create_engine
from omnigent.server import approval_gate, bot_push
from omnigent.server.agent_account_tokens import derive_push_secret
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.bot_push_store import BotPushStore
from omnigent.stores.chat_store import AccountStatus
from omnigent.stores.chat_store.sqlalchemy_store import (
    SqlAlchemyChatStore,
    encode_project_ids,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.chat_testkit import (
    JENS,
    ensure_live_user,
    headers_for,
    tool_payload,
    tools_call,
)

FIRST_PORT = 9101
HOOK_PATH = "/v1/sessions/{session_id}/hooks/permission-request"


class MockReceivers:
    """Local stand-in for every bot callback, keyed by URL port."""

    def __init__(self) -> None:
        self.requests: dict[int, list[httpx.Request]] = defaultdict(list)
        self.status: dict[int, int] = {}
        #: Ports that answer the MCP Events endpoint check with a wrong challenge.
        self.wrong_challenge: set[int] = set()

    def handle(self, request: httpx.Request) -> httpx.Response:
        port = request.url.port or 0
        self.requests[port].append(request)
        body = json.loads(request.content)
        if body.get("type") == "verification" and self.status.get(port, 200) == 200:
            challenge = "wrong" if port in self.wrong_challenge else body["challenge"]
            return httpx.Response(200, json={"challenge": challenge})
        return httpx.Response(self.status.get(port, 200))

    def events(self, port: int, event_type: str) -> list[httpx.Request]:
        return [
            r for r in self.requests[port] if r.headers.get("x-omnigent-event-type") == event_type
        ]

    def json_bodies(self, port: int) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests[port]]


@dataclass
class Outcome:
    """Result of a bot (MCP) or owner (REST) call, normalised for assertions."""

    ok: bool
    code: str | None
    status: int | None
    text: str
    payload: dict[str, Any]

    @classmethod
    def of(cls, response: httpx.Response) -> Outcome:
        result = response.json()["result"]
        text = result["content"][0]["text"] if result.get("content") else ""
        if result.get("isError"):
            structured = result.get("structuredContent") or {}
            return cls(False, structured.get("code"), None, text, structured)
        try:
            payload = tool_payload(response)
        except (ValueError, KeyError):
            payload = {}
        return cls(True, None, 200, text, payload)

    @classmethod
    def of_rest(cls, response: httpx.Response) -> Outcome:
        body = response.json() if response.content else {}
        error = body.get("error") if isinstance(body, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        return cls(response.is_success, code, response.status_code, response.text, body)


@dataclass
class Bot:
    account_id: str
    handle: str
    token: str
    owner: str
    port: int | None

    @property
    def url(self) -> str | None:
        return None if self.port is None else f"https://127.0.0.1:{self.port}/hook"

    @property
    def decider(self) -> str:
        return f"agent:{self.account_id}/{self.handle}"

    @property
    def headers(self) -> dict[str, str]:
        return headers_for(token=self.token)


@dataclass
class World:
    client: httpx.AsyncClient
    db_uri: str
    tmp_path: Path
    project_id: str
    workspace: Path
    agent_id: str
    session_id: str
    receivers: MockReceivers
    _ports: list[int] = field(default_factory=lambda: [FIRST_PORT])

    # ── accounts ──
    def make_bot(
        self,
        handle: str,
        *,
        owner: str = JENS,
        project_ids: tuple[str, ...] | None = None,
        approval_member: bool = True,
        unscoped: bool = False,
        mcp_preset: str | None = None,
        callback: bool = True,
        callback_type: str = "omnigent_signed",
        callback_auth: str | None = None,
        events: tuple[str, ...] | None = None,
    ) -> Bot:
        """A project-scoped bot. Cross-owner membership is set directly in the DB."""
        ensure_live_user(self.db_uri, owner)
        own_project = self.project_id
        if owner != JENS:
            own_project = uuid.uuid4().hex
            SqlAlchemyProjectStore(self.db_uri).create(own_project, f"p-{handle}", owner)
        scope = project_ids if project_ids is not None else (self.project_id,)
        initial_scope = None if unscoped else (own_project,)
        result = SqlAlchemyChatStore(self.db_uri).create_agent_account(
            owner,
            handle,
            handle,
            project_ids=initial_scope,
            approval_member=approval_member,
            mcp_preset=mcp_preset,
        )
        assert result.status is AccountStatus.CREATED, result.status
        assert result.issue is not None
        account = result.issue.account
        if not unscoped and scope != initial_scope:
            with Session(get_or_create_engine(self.db_uri)) as session:
                session.execute(
                    update(SqlChatAgentAccount)
                    .where(SqlChatAgentAccount.id == account.id)
                    .values(project_ids=encode_project_ids(scope))
                )
                session.commit()
        port = None
        if callback:
            port = self._ports[-1]
            self._ports.append(port + 1)
            store = self.push_store
            assert store.set_callback(
                account.id,
                webhook_url=f"https://127.0.0.1:{port}/hook",
                callback_type=callback_type,
                callback_auth=callback_auth,
                push_events=events,
            )
            if callback_type == bot_push.OMNIGENT_SIGNED:
                assert store.issue_push_secret(account.id) == 1
        return Bot(account.id, handle, result.issue.token, owner, port)

    @property
    def push_store(self) -> BotPushStore:
        store = bot_push.store_for(self.db_uri)
        assert store is not None
        return store

    def secret(self, bot: Bot, version: int = 1) -> str:
        return derive_push_secret(bot.account_id, version)

    # ── sessions ──
    def new_session(
        self,
        *,
        parent: str | None = None,
        project_id: str | None = ...,  # type: ignore[assignment]
        with_workspace: bool = True,
    ) -> str:
        store = SqlAlchemyConversationStore(self.db_uri)
        conversation = store.create_conversation(
            kind="sub_agent" if parent else "default",
            agent_id=self.agent_id,
            parent_conversation_id=parent,
            workspace=str(self.workspace) if with_workspace else None,
            project_id=self.project_id if project_id is ... else project_id,
        )
        permissions = SqlAlchemyPermissionStore(self.db_uri)
        permissions.ensure_user(JENS)
        permissions.grant(JENS, conversation.id, LEVEL_OWNER)
        return conversation.id

    # ── hook ──
    def hook_body(
        self, tool_name: str, tool_input: dict[str, Any], elicitation_id: str | None = None
    ) -> dict[str, Any]:
        return {
            "session_id": "claude_sess_aap",
            "cwd": str(self.workspace),
            "permission_mode": "default",
            "hook_event_name": "PermissionRequest",
            "tool_name": tool_name,
            "tool_input": tool_input,
            "_omnigent_elicitation_id": elicitation_id or "elicit_claude_" + uuid.uuid4().hex,
        }

    def post_hook(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        *,
        session_id: str | None = None,
        elicitation_id: str | None = None,
    ) -> tuple[str, asyncio.Task[httpx.Response]]:
        """Start the long-poll hook; returns ``(elicitation_id, task)``."""
        body = self.hook_body(tool_name, tool_input, elicitation_id)
        sid = session_id or self.session_id
        task = asyncio.create_task(
            self.client.post(
                HOOK_PATH.format(session_id=sid), json=body, headers=headers_for(JENS)
            )
        )
        return body["_omnigent_elicitation_id"], task

    async def hook(
        self, tool_name: str, tool_input: dict[str, Any], **kwargs: Any
    ) -> httpx.Response:
        _eid, task = self.post_hook(tool_name, tool_input, **kwargs)
        return await asyncio.wait_for(task, 30)

    # ── reads ──
    async def pending(self, bot: Bot, project_id: str | None = None) -> Outcome:
        """The bot pull path: MCP ``approvals_pending`` (ogc_ tokens only reach /mcp)."""
        args = {"project_id": project_id} if project_id else {}
        return Outcome.of(
            await tools_call(self.client, "approvals_pending", args, token=bot.token)
        )

    async def pending_ids(self, bot: Bot) -> list[str]:
        outcome = await self.pending(bot)
        assert outcome.ok, outcome
        return [row["elicitation_id"] for row in outcome.payload["data"]]

    async def wait_pending(self, bot: Bot, elicitation_id: str) -> dict[str, Any]:
        """Poll the bot pull tool until the escalation is listed."""
        deadline = asyncio.get_running_loop().time() + 15
        while asyncio.get_running_loop().time() < deadline:
            outcome = await self.pending(bot)
            if outcome.ok:
                for row in outcome.payload["data"]:
                    if row["elicitation_id"] == elicitation_id:
                        return row
            await asyncio.sleep(0.05)
        raise AssertionError(f"{elicitation_id} never became pending for {bot.handle}")

    async def wait_queued(self, bot: Bot, elicitation_id: str) -> None:
        """Wait for the ``approval.requested`` row, written after the escalation is visible."""
        deadline = asyncio.get_running_loop().time() + 15
        while asyncio.get_running_loop().time() < deadline:
            if any(
                row.event_type == "approval.requested" and elicitation_id in row.payload
                for row in self.deliveries(bot)
            ):
                return
            await asyncio.sleep(0.05)
        raise AssertionError(f"{elicitation_id} was never queued for {bot.handle}")

    async def owner_pending_ids(self, session_id: str | None = None) -> list[str]:
        response = await self.client.get(
            f"/v1/sessions/{session_id or self.session_id}", headers=headers_for(JENS)
        )
        response.raise_for_status()
        return [e["elicitation_id"] for e in response.json().get("pending_elicitations") or []]

    async def resolve(
        self,
        bot: Bot | None,
        elicitation_id: str,
        action: str,
        *,
        session_id: str | None = None,
        via_session: str | None = None,
        content: dict[str, Any] | None = None,
    ) -> Outcome:
        """Bots answer through MCP ``answer_elicitation``; humans and parents use REST."""
        sid = session_id or self.session_id
        body: dict[str, Any] = {"action": action}
        if content is not None:
            body["content"] = content
        if bot is not None:
            return Outcome.of(
                await tools_call(
                    self.client,
                    "answer_elicitation",
                    {
                        "session_id": sid,
                        "elicitation_id": elicitation_id,
                        **body,
                        "confirm": True,
                    },
                    token=bot.token,
                )
            )
        query = f"?via_session={via_session}" if via_session else ""
        response = await self.client.post(
            f"/v1/sessions/{sid}/elicitations/{elicitation_id}/resolve{query}",
            json=body,
            headers=headers_for(JENS),
        )
        return Outcome.of_rest(response)

    def audit(self, elicitation_id: str | None = None, session_id: str | None = None):
        from omnigent.stores.approval_store import ApprovalStore

        rows = ApprovalStore(self.db_uri).list_audit(session_id=session_id or self.session_id)
        if elicitation_id is not None:
            rows = [r for r in rows if r.elicitation_id == elicitation_id]
        return sorted(rows, key=lambda r: r.at)

    def escalation(self, elicitation_id: str):
        from omnigent.stores.approval_store import ApprovalStore

        return ApprovalStore(self.db_uri).get_escalation(elicitation_id)

    # ── push ──
    async def deliver(self, *, now_us: int | None = None) -> int:
        """Run the dispatcher once per due batch against the mock receivers."""
        store = self.push_store
        delivered = 0
        transport = httpx.MockTransport(self.receivers.handle)
        async with httpx.AsyncClient(transport=transport) as http:
            for _ in range(20):
                if now_us is None:
                    claimed = await bot_push.run_once(http, store)
                else:
                    batch = store.claim_batch(limit=25, now_us=now_us, lease_us=60_000_000)
                    for row in batch:
                        await bot_push.deliver_row(http, store, row)
                    claimed = len(batch)
                if claimed == 0:
                    break
                delivered += claimed
        return delivered

    def deliveries(self, bot: Bot):
        return self.push_store.list_deliveries(account_ids=[bot.account_id], limit=200)


def policy_settings(
    monkeypatch: pytest.MonkeyPatch, **overrides: Any
) -> Callable[[], approval_gate.ApprovalSettings]:
    """Patch ``approval_gate.approval_settings`` (timeout, global policy file)."""
    settings = approval_gate.ApprovalSettings(**overrides)
    monkeypatch.setattr(approval_gate, "approval_settings", lambda: settings)
    return lambda: settings
