"""E2E UI: automatic approvals (ADR-0012, AC-AAP-018 and the browser half of AC-AAP-039).

A dedicated multi-user server (isolated data dir, free port, never a dev
port) runs with bot push enabled for 127.0.0.1 and a local HTTP receiver
standing in for a bot webhook. The native Claude permission hook is driven the
way the real hook subprocess does it (synthetic ``PermissionRequest`` POST),
so no Claude CLI is needed. Desktop (1280x800) and phone (390x844) both run.

Covers:

- AC-AAP-018: a ``Read`` inside the workspace produces no approval card.
- AC-AAP-008 (UI side): an R2 call in a project with member bots is
  ``pending_bot`` and no owner card or inbox item appears.
- AC-AAP-040: the same escalation shows a non-interactive "Waiting for
  project bots" indicator (tool + rule id); after the bot answers and a
  reload it is gone.
- AC-AAP-039: onboarding start -> submit with callback -> approve -> secret shown
  once -> ping delivered -> escalation pushed -> bot answers -> resolved.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Browser, Page, expect

from omnigent.server import bot_push
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.feature_flags import FEATURES_ENV_VAR
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.browser import user_page
from tests._helpers.polling import poll_until
from tests.e2e_ui.collaboration._multi_user_server import (
    MultiUserServer,
    spawn_multi_user_server,
)
from tests.server.chat_testkit import AGENT_SECRET
from tests.server.test_mcp_onboarding import _answers, _write_guide

OWNER_EMAIL = "aap-owner@ui.test"
OWNER = {"X-Forwarded-Email": OWNER_EMAIL}
APPROVAL_CARD = '[data-testid="approval-card"]'
INBOX_ITEM = '[data-testid="inbox-item"]'
PENDING_BOT_INDICATOR = '[data-testid="pending-bot-indicator"]'
PENDING_BOT_ITEM = '[data-testid="pending-bot-item"]'
VIEWPORTS = [
    pytest.param({"width": 1280, "height": 800}, id="desktop-1280x800"),
    pytest.param({"width": 390, "height": 844}, id="phone-390x844"),
]
CURL = {"command": "curl https://example.com/health"}


class LocalReceiver:
    """A bot webhook on 127.0.0.1 that records every POST."""

    def __init__(self) -> None:
        self.requests: list[tuple[dict[str, str], bytes]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("content-length", "0"))
                body = self.rfile.read(length)
                outer.requests.append(({k.lower(): v for k, v in self.headers.items()}, body))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/hook"

    def events(self, event_type: str) -> list[tuple[dict[str, str], bytes]]:
        return [r for r in self.requests if r[0].get("x-omnigent-event-type") == event_type]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@dataclass
class Bot:
    account_id: str
    handle: str
    token: str


@dataclass
class AapServer:
    server: MultiUserServer
    db_uri: str
    project_id: str
    workspace: Path
    agent_id: str
    orchestrator: Bot
    receivers: list[LocalReceiver] = field(default_factory=list)

    @property
    def base_url(self) -> str:
        return self.server.base_url

    def new_receiver(self) -> LocalReceiver:
        receiver = LocalReceiver()
        self.receivers.append(receiver)
        return receiver

    def new_session(self, *, project: bool = True) -> str:
        """A top-level owner session rooted at the workspace, filed in the project."""
        store = SqlAlchemyConversationStore(self.db_uri)
        conversation = store.create_conversation(
            agent_id=self.agent_id,
            workspace=str(self.workspace),
            project_id=self.project_id if project else None,
        )
        permissions = SqlAlchemyPermissionStore(self.db_uri)
        permissions.ensure_user(OWNER_EMAIL)
        permissions.grant(OWNER_EMAIL, conversation.id, LEVEL_OWNER)
        return conversation.id

    def mcp(
        self, name: str, args: dict[str, Any], *, bot: Bot | None = None
    ) -> tuple[bool, dict[str, Any]]:
        """Call an MCP tool as the owner or as a bot; return ``(ok, structured payload)``."""
        headers = {"MCP-Protocol-Version": "2025-11-25"}
        headers.update(OWNER if bot is None else {"authorization": f"Bearer {bot.token}"})
        response = httpx.post(
            f"{self.base_url}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            },
            headers=headers,
            timeout=30.0,
        )
        response.raise_for_status()
        result = response.json()["result"]
        structured = result.get("structuredContent")
        if not isinstance(structured, dict):
            text = result["content"][0]["text"] if result.get("content") else "{}"
            try:
                structured = json.loads(text)
            except ValueError:
                structured = {"text": text}
        return result.get("isError") is not True, structured

    def create_bot(self, handle: str) -> Bot:
        created = httpx.post(
            f"{self.base_url}/v1/agent-accounts",
            json={"display_name": handle, "handle": handle, "project_ids": [self.project_id]},
            headers=OWNER,
            timeout=30.0,
        )
        created.raise_for_status()
        return Bot(created.json()["account"]["id"], handle, created.json()["token"])

    def pending_ids(self, bot: Bot) -> list[str]:
        ok, payload = self.mcp("approvals_pending", {}, bot=bot)
        assert ok, payload
        return [row["elicitation_id"] for row in payload["data"]]

    def start_hook(
        self, session_id: str, tool_name: str, tool_input: dict[str, Any]
    ) -> tuple[str, dict[str, Any], threading.Thread]:
        """Long-poll the permission hook like the native hook subprocess; returns the sink."""
        elicitation_id = "elicit_claude_" + uuid.uuid4().hex
        sink: dict[str, Any] = {}

        def _run() -> None:
            try:
                sink["resp"] = httpx.post(
                    f"{self.base_url}/v1/sessions/{session_id}/hooks/permission-request",
                    json={
                        "session_id": "claude_sess_aap",
                        "cwd": str(self.workspace),
                        "permission_mode": "default",
                        "hook_event_name": "PermissionRequest",
                        "tool_name": tool_name,
                        "tool_input": tool_input,
                        "_omnigent_elicitation_id": elicitation_id,
                    },
                    headers=OWNER,
                    timeout=120.0,
                )
            except Exception as exc:  # surfaced through the sink
                sink["error"] = exc

        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
        return elicitation_id, sink, worker

    def hook_behavior(self, sink: dict[str, Any]) -> str:
        assert "error" not in sink, sink.get("error")
        return sink["resp"].json()["hookSpecificOutput"]["decision"]["behavior"]


@pytest.fixture(scope="module")
def aap(
    built_spa: None,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[AapServer]:
    """Throwaway multi-user server: own data dir, bot push open for 127.0.0.1, one project."""
    server_tmp = tmp_path_factory.mktemp("e2e_ui_auto_approvals")
    workspace = (server_tmp / "workspace").resolve()
    workspace.mkdir()
    (workspace / "README.md").write_text("hello\n")
    guides = server_tmp / "guides"
    env = {
        FEATURES_ENV_VAR: "agent_onboarding",
        "OMNIGENT_CHAT_AGENT_SECRET": AGENT_SECRET,
        "OMNIGENT_BOT_PUSH_ALLOW_LOCALHOST": "1",
        "OMNIGENT_ONBOARDING_GUIDES_DIR": str(guides),
        "OMNIGENT_AGENT_MCP_RPM": "10000",
    }
    for server in spawn_multi_user_server(
        mock_llm_server_url, server_tmp, extra_server_env=env, admin_email=OWNER_EMAIL
    ):
        project = httpx.post(
            f"{server.base_url}/v1/projects",
            json={"name": "aap-e2e", "config": {"workspace": str(workspace)}},
            headers=OWNER,
            timeout=30.0,
        )
        project.raise_for_status()
        project_id = project.json()["id"]
        _write_guide(guides, project_id)
        agent = httpx.get(
            f"{server.base_url}/v1/sessions/{server.session_id}/agent", headers=OWNER
        )
        agent.raise_for_status()
        built = AapServer(
            server=server,
            db_uri=f"sqlite:///{server_tmp / 'chat.db'}",
            project_id=project_id,
            workspace=workspace,
            agent_id=agent.json()["id"],
            orchestrator=Bot("", "", ""),
        )
        built.orchestrator = built.create_bot("onboarding-orchestrator")
        try:
            yield built
        finally:
            for receiver in built.receivers:
                receiver.close()


def _open_session(page: Page, aap: AapServer, session_id: str) -> None:
    page.goto(f"{aap.server.public_url}/c/{session_id}")
    expect(page.get_by_placeholder("Send a message…")).to_be_visible(timeout=60_000)


def _assert_no_card(page: Page) -> None:
    page.wait_for_timeout(1_500)  # a card, if one were published, renders well within this
    expect(page.locator(APPROVAL_CARD)).to_have_count(0)


# ── AC-AAP-018 ───────────────────────────────────────────────────────


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_ac_aap_018_native_claude_read_in_workspace_shows_no_approval_card(
    browser: Browser, aap: AapServer, viewport: dict[str, int]
) -> None:
    """AC-AAP-018: a Read inside the workspace is auto-approved; the chat shows no card."""
    session_id = aap.new_session()
    with user_page(browser, headers=OWNER, viewport=viewport) as page:
        _open_session(page, aap, session_id)

        _eid, sink, worker = aap.start_hook(session_id, "Read", {"file_path": "README.md"})
        worker.join(timeout=30)

        assert aap.hook_behavior(sink) == "allow"
        _assert_no_card(page)


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_ac_aap_018_control_r2_without_member_bots_still_renders_the_owner_card(
    browser: Browser, aap: AapServer, viewport: dict[str, int]
) -> None:
    """AC-AAP-018 control (AC-AAP-017): the same page does show a card for an owner-only R2."""
    session_id = aap.new_session(project=False)
    with user_page(browser, headers=OWNER, viewport=viewport) as page:
        _open_session(page, aap, session_id)

        eid, _sink, worker = aap.start_hook(session_id, "Bash", CURL)
        try:
            expect(page.locator(APPROVAL_CARD)).to_have_count(1, timeout=30_000)
        finally:
            httpx.post(
                f"{aap.base_url}/v1/sessions/{session_id}/events",
                json={"type": "approval", "data": {"elicitation_id": eid, "action": "decline"}},
                headers=OWNER,
                timeout=30.0,
            )
            worker.join(timeout=30)


# ── AC-AAP-008 (UI side) ─────────────────────────────────────────────


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_ac_aap_008_r2_with_member_bot_is_pending_bot_and_no_owner_card_or_inbox_item(
    browser: Browser, aap: AapServer, viewport: dict[str, int]
) -> None:
    """AC-AAP-008/040: R2 with a member bot waits for the bot; the owner sees the
    passive pending_bot indicator (no card), and it is gone after the answer + reload."""
    bot = aap.create_bot(f"pending-{viewport['width']}")
    session_id = aap.new_session()
    with user_page(browser, headers=OWNER, viewport=viewport) as page:
        _open_session(page, aap, session_id)
        eid, sink, worker = aap.start_hook(session_id, "Bash", CURL)

        poll_until(lambda: eid in aap.pending_ids(bot), timeout_s=30)
        _assert_no_card(page)
        # AC-AAP-040: the escalated call is visible as a passive status strip.
        # A reload fetches a fresh snapshot, which is how the strip hydrates
        # for an escalation raised after the page opened.
        _open_session(page, aap, session_id)
        indicator = page.locator(PENDING_BOT_INDICATOR)
        expect(indicator).to_be_visible(timeout=30_000)
        expect(indicator).to_contain_text("Waiting for project bots")
        item = page.locator(PENDING_BOT_ITEM)
        expect(item).to_have_count(1)
        expect(item.first).to_contain_text("Bash")
        expect(item.first).to_contain_text("r2.network_command")  # the escalating rule id
        # Non-interactive: no approve/deny affordance, and still no owner card.
        expect(indicator.locator("button")).to_have_count(0)
        expect(page.locator(APPROVAL_CARD)).to_have_count(0)
        # Fits the viewport without horizontal scroll (phone 390x844 included).
        assert page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        )
        page.goto(f"{aap.server.public_url}/inbox")
        page.wait_for_timeout(1_500)
        expect(page.locator(INBOX_ITEM)).to_have_count(0)

        ok, _payload = aap.mcp(
            "answer_elicitation",
            {
                "session_id": session_id,
                "elicitation_id": eid,
                "action": "decline",
                "confirm": True,
            },
            bot=bot,
        )
        worker.join(timeout=30)
        assert ok
        assert aap.hook_behavior(sink) == "deny"
        # AC-AAP-040: after the bot answered, a reload shows no indicator.
        _open_session(page, aap, session_id)
        expect(page.locator(PENDING_BOT_INDICATOR)).to_have_count(0)
        expect(page.locator(PENDING_BOT_ITEM)).to_have_count(0)
        _assert_no_card(page)


# ── AC-AAP-039 (browser half) ────────────────────────────────────────


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_ac_aap_039_full_onboarding_to_a_pushed_and_answered_escalation(
    browser: Browser, aap: AapServer, viewport: dict[str, int]
) -> None:
    """AC-AAP-039: start -> submit+callback -> approve -> secret once -> ping -> push -> answer."""
    receiver = aap.new_receiver()
    bot = aap.create_bot(f"onboarded-{viewport['width']}")

    ok, started = aap.mcp(
        "onboarding_start",
        {"account": bot.handle, "project_id": aap.project_id, "confirm": True},
    )
    assert ok and started["status"] == "invited", started
    ok, guide = aap.mcp("onboarding_get_guide", {"project_id": aap.project_id}, bot=bot)
    assert ok, guide
    ok, submitted = aap.mcp(
        "onboarding_submit_answers",
        {
            "project_id": aap.project_id,
            "guide_hash": guide["guide_hash"],
            "answers": _answers(),
            "callback_url": receiver.url,
            "confirm": True,
        },
        bot=bot,
    )
    assert ok, submitted
    secret = submitted["bot_push"]["signing_secret"]
    ok, reviewed = aap.mcp(
        "onboarding_review",
        {
            "account": bot.handle,
            "project_id": aap.project_id,
            "verdict": "PASS",
            "reviewer": "deepseek",
            "fallback_for_claude": True,
            "confirm": True,
        },
        bot=aap.orchestrator,
    )
    assert ok, reviewed
    ok, approved = aap.mcp(
        "onboarding_approve",
        {"account": bot.handle, "project_id": aap.project_id, "confirm": True},
    )

    assert ok and approved["status"] == "active", approved
    assert approved["push_test"]["status"] == "delivered", approved
    (ping_headers, ping_body) = receiver.events("bot_push.test")[0]
    assert bot_push.verify_signature(
        secrets=[secret],
        timestamp=ping_headers["x-omnigent-timestamp"],
        signature_header=ping_headers["x-omnigent-signature"],
        body=ping_body,
    )
    ok, again = aap.mcp("onboarding_status", {"project_id": aap.project_id, "account": bot.handle})
    assert ok and secret not in json.dumps(again)

    session_id = aap.new_session()
    with user_page(browser, headers=OWNER, viewport=viewport) as page:
        _open_session(page, aap, session_id)
        eid, sink, worker = aap.start_hook(session_id, "Bash", CURL)

        poll_until(lambda: eid in aap.pending_ids(bot), timeout_s=30)
        poll_until(lambda: bool(receiver.events("approval.requested")), timeout_s=60)
        pushed = json.loads(receiver.events("approval.requested")[0][1])
        assert pushed["data"]["elicitation_id"] == eid
        _assert_no_card(page)

        ok, _answer = aap.mcp(
            "answer_elicitation",
            {"session_id": session_id, "elicitation_id": eid, "action": "accept", "confirm": True},
            bot=bot,
        )
        worker.join(timeout=30)
        assert ok
        assert aap.hook_behavior(sink) == "allow"
        poll_until(lambda: bool(receiver.events("approval.resolved")), timeout_s=60)
        _assert_no_card(page)

    ok, log = aap.mcp("bot_push_deliveries", {}, bot=bot)
    delivered = {row["event_type"] for row in log["data"] if row["status"] == "delivered"}
    assert ok and {"bot_push.test", "approval.requested", "approval.resolved"} <= delivered
