"""MCP Events (``io.modelcontextprotocol/events``) for ``/mcp``.

Off by default. ``mcp_events.enabled: true`` in the server config turns it on
and off without a restart; while it is off nothing is recorded, served, or
delivered. ``bot_push.publish`` is the one place that records events.

A request gets the methods only when it uses protocol ``2026-07-28`` and
declares the extension in its ``_meta``. Every other request is answered as if
the extension did not exist.
"""

from __future__ import annotations

import base64
import binascii
import logging
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from omnigent.db.account_authority import account_generation, account_registration
from omnigent.db.db_models import current_workspace_id
from omnigent.db.utils import now_epoch_us
from omnigent.server.event_catalog import (
    CHAT_MENTION,
    EVENT_DEFINITIONS,
    EVENTS_BY_NAME,
    describe,
    event_payload,
)
from omnigent.stores.mcp_event_store import (
    SCAN_LIMIT,
    LoggedEvent,
    McpEventStore,
    NewEvent,
    log_event_id,
)
from omnigent.util.uuid import normalize_uuid

_logger = logging.getLogger(__name__)

EXTENSION = "io.modelcontextprotocol/events"
_CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
_SETTINGS_TTL_SECONDS = 1.0
#: How long a client may keep ``server/discover`` and the lists.
_CACHE_TTL_MS = 60_000
_CACHEABLE = frozenset(
    {"server/discover", "tools/list", "prompts/list", "resources/list", "resources/read"}
)
_NEXT_POLL_MS = 5_000
_MAX_EVENTS = 100
#: A cursor no log reaches, so an unreadable one is answered like a lost one.
_LOST_CURSOR = 2**62

INVALID_PARAMS = -32602
HEADER_MISMATCH = -32020
NOT_FOUND = -32023
FORBIDDEN = -32024
RESOURCE_EXHAUSTED = -32025
UNSUPPORTED = -32026
CALLBACK_ENDPOINT_ERROR = -32027


class EventsError(Exception):
    """A JSON-RPC error of an ``events/*`` method."""

    def __init__(
        self, code: int, message: str, *, data: dict[str, Any] | None = None, status: int = 200
    ) -> None:
        super().__init__(message)
        self.rpc_code = code
        self.data = data
        self.status = status


# ── Switch and recording ─────────────────────────────────────────────

_enabled_cache: tuple[float, bool] | None = None
_was_on = False
#: Workspaces with an event this process did not record after the switch had been on.
# custom-lint: disable-next=workspace-scoped-cache -- holds workspace ids
_missed: set[int] = set()
# custom-lint: disable-next=workspace-scoped-cache -- keyed by DB URI; queries scope by workspace
_stores: dict[str, McpEventStore] = {}
_stores_lock = threading.Lock()


def enabled() -> bool:
    """Read ``mcp_events.enabled`` from the server config, cached for a second."""
    global _enabled_cache, _was_on
    now = time.monotonic()
    if _enabled_cache is not None and now - _enabled_cache[0] < _SETTINGS_TTL_SECONDS:
        return _enabled_cache[1]
    from omnigent.server.server_config import load_server_config

    raw = load_server_config().get("mcp_events")
    value = raw.get("enabled", False) if isinstance(raw, Mapping) else False
    if not isinstance(value, bool):
        _logger.error("mcp_events.enabled must be a boolean; keeping MCP Events off")
        value = False
    _was_on = _was_on or value
    _enabled_cache = (now, value)
    return value


def reset_for_tests() -> None:
    """Drop the cached switch, the stores, and the note of missed events."""
    global _enabled_cache, _was_on
    _enabled_cache = None
    _was_on = False
    _missed.clear()
    _stores.clear()


def store_for(location: str | None = None) -> McpEventStore | None:
    """The event store in the database of the bot-push outbox."""
    from omnigent.server import bot_push

    outbox = bot_push.store_for(location)
    if outbox is None:
        return None
    with _stores_lock:
        found = _stores.get(outbox.storage_location)
        if found is None:
            found = McpEventStore(outbox.storage_location)
            _stores[outbox.storage_location] = found
        return found


def note_skipped_event(event_type: str) -> None:
    """Remember a gap while events are off, even when bot push skips project lookup."""
    if _was_on and event_type in EVENTS_BY_NAME:
        _missed.add(current_workspace_id())


def record(
    *,
    event_type: str,
    project_id: str | None,
    session_id: str | None,
    data: Mapping[str, Any],
    dedupe_key: str,
    principal_id: str | None = None,
    location: str | None = None,
) -> None:
    """Append one event to the log. Never raises, so bot push is unaffected.

    :param principal_id: The only principal that may see it (a mention).
    """
    workspace = current_workspace_id()
    if event_type not in EVENTS_BY_NAME:
        return
    if not enabled():
        note_skipped_event(event_type)
        return
    try:
        store = store_for(location)
        if store is None:
            return
        project, session = normalize_uuid(project_id), normalize_uuid(session_id)
        recipient = f":{principal_id}" if principal_id is not None else ""
        store.append(
            NewEvent(
                event_id=log_event_id(event_type, f"{dedupe_key}{recipient}"),
                name=event_type,
                project_id=project,
                session_id=session,
                data=event_payload(event_type, project, session, data),
                principal_id=principal_id,
            ),
            now_us=now_epoch_us(),
            after_gap=workspace in _missed,
        )
        _missed.discard(workspace)
    except Exception:
        _missed.add(workspace)
        _logger.exception("MCP event %s was not recorded", event_type)
        return
    from omnigent.server.mcp_event_webhooks import request_delivery

    request_delivery()


# ── Who may see what ─────────────────────────────────────────────────


@dataclass(frozen=True)
class Viewer:
    """The rights an event is checked against, for a request or a webhook delivery.

    :param user_id: The human whose rights apply, ``None`` without auth.
    :param account_id: The agent account, when the principal is one.
    :param project_ids: Its project allow-list, ``None`` when unscoped.
    :param credential: Changes when the credentials are replaced: a person's account
        generation, or the version of an agent account's token.
    :param account_generation: What a subscription is bound to: the credential, and for
        an agent account also its owner's account.
    :param read_only: An observer account, which may poll but not subscribe.
    """

    principal_id: str | None
    user_id: str | None
    account_id: str | None = None
    project_ids: frozenset[str] | None = None
    credential: str | None = None
    account_generation: str | None = None
    read_only: bool = False


def _event_storage_location() -> str | None:
    """Use the event database for account and project access checks."""
    store = store_for()
    return store.storage_location if store is not None else None


def viewer_for(app: Any, principal_id: str | None) -> Viewer | None:
    """The current rights of *principal_id*, ``None`` when it may no longer act."""
    from omnigent.server.chat_access import principal_kind
    from omnigent.stores.onboarding_store import OnboardingStore

    if principal_id is None:
        return Viewer(None, None)
    user_id, account_id, project_ids = principal_id, None, None
    credential, read_only = None, False
    if principal_kind(principal_id) == "agent_account":
        location_uri = _event_storage_location()
        account = (
            OnboardingStore(location_uri).account_by_principal(principal_id)
            if location_uri is not None
            else None
        )
        if account is None:
            return None
        user_id, account_id = account.owner_id, account.id
        credential, read_only = str(account.secret_version), account.mcp_preset == "observer"
        if account.project_ids is not None:
            project_ids = frozenset(account.project_ids)
    owner_live = getattr(app.state.team_chat_store, "owner_account_live", None)
    if callable(owner_live) and owner_live(user_id) is False:
        return None
    permissions = app.state.permission_store
    user = permissions.get_user(user_id) if permissions is not None else None
    if account_id is None:
        credential = generation = user.account_generation if user is not None else None
    else:
        registration = account_registration(user.created_at) if user is not None else None
        generation = f"{credential}:{registration or ''}"
    return Viewer(
        principal_id, user_id, account_id, project_ids, credential, generation, read_only
    )


class Access:
    """Checks events for one viewer, remembering the answers for one page."""

    def __init__(self, app: Any, viewer: Viewer) -> None:
        self._app = app
        self._viewer = viewer
        self.account_generation = viewer.account_generation
        self._sessions: dict[str, bool] = {}
        self._projects: dict[str, bool] = {}
        self._active: frozenset[str] | None = None

    def allows(self, event: LoggedEvent) -> bool:
        """Whether the viewer may see *event*."""
        viewer = self._viewer
        if event.principal_id is not None and event.principal_id != viewer.principal_id:
            return False
        if event.name == CHAT_MENTION:
            return self._reads_channel(event.data.get("channel_id"))
        if event.session_id is not None:
            return self.reads_session(event.session_id)
        if viewer.account_id is not None and event.data.get("account_id") == viewer.account_id:
            return True  # its own onboarding, also before it is a member
        if event.project_id is None:
            return False
        if viewer.project_ids is not None:
            return event.project_id in self._active_scoped_projects()
        return self.reads_project(event.project_id)

    def reads_session(self, session_id: str) -> bool:
        """Whether the viewer may read the session, as ``GET /v1/sessions/{id}`` decides."""
        if session_id not in self._sessions:
            self._sessions[session_id] = self._check_session(session_id)
        return self._sessions[session_id]

    def reads_project(self, project_id: str) -> bool:
        """Whether the viewer may name the project as a filter."""
        if project_id not in self._projects:
            self._projects[project_id] = self._check_project(project_id)
        return self._projects[project_id]

    def _check_session(self, session_id: str) -> bool:
        from omnigent.runtime import get_conversation_store
        from omnigent.server.agent_project_scope import (
            ProjectScope,
            bind_project_scope,
            session_in_scope,
        )
        from omnigent.server.auth import LEVEL_READ
        from omnigent.server.permissions import check_session_access

        viewer, permissions = self._viewer, self._app.state.permission_store
        conversations = get_conversation_store()
        if viewer.project_ids is not None:
            # An account whose onboarding is not active reaches no session.
            scope = ProjectScope(viewer.account_id or "", self._active_scoped_projects())
            if not session_in_scope(scope, session_id, conversations):
                return False
        if viewer.user_id is None or permissions is None:
            return conversations.get_conversation(session_id) is not None
        # The scope is applied above, without an audit entry for each skipped event.
        with bind_project_scope(None), _project_grants(self._app):
            return check_session_access(
                viewer.user_id, session_id, LEVEL_READ, permissions, conversations
            )

    def _check_project(self, project_id: str) -> bool:
        from omnigent.server.auth import effective_admin
        from omnigent.stores.onboarding_store import OnboardingStore

        viewer, permissions = self._viewer, self._app.state.permission_store
        if viewer.project_ids is not None:
            return project_id in viewer.project_ids
        if viewer.user_id is None or permissions is None:
            return True
        if effective_admin(permissions.is_admin(viewer.user_id)):
            return True
        location_uri = _event_storage_location()
        return location_uri is not None and OnboardingStore(location_uri).project_owned(
            viewer.user_id, project_id
        )

    def _active_scoped_projects(self) -> frozenset[str]:
        from omnigent.stores.approval_store import ApprovalStore

        if self._active is None:
            location_uri, account_id = _event_storage_location(), self._viewer.account_id
            self._active = (
                frozenset(ApprovalStore(location_uri).scoped_project_ids(account_id))
                if location_uri is not None and account_id is not None
                else frozenset()
            )
        return self._active

    def _reads_channel(self, channel_id: object) -> bool:
        from omnigent.errors import OmnigentError
        from omnigent.server.chat_access import require_read

        chat, principal_id = self._app.state.team_chat_store, self._viewer.principal_id
        channel = chat.get_channel(channel_id) if isinstance(channel_id, str) and chat else None
        if channel is None or principal_id is None:
            return False
        try:
            require_read(chat, channel, principal_id)
        except OmnigentError:
            return False
        return True


@contextmanager
def _project_grants(app: Any) -> Iterator[None]:
    """Count access through shared projects, which only requests get by themselves."""
    from omnigent.server.permissions import project_session_access_scope

    access = getattr(app.state, "factory", None)
    if access is None:
        yield
        return
    with project_session_access_scope(access):
        yield


# ── Requests ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class EventsCaller:
    """Who sent an ``events/*`` request.

    :param read_only: The caller may store nothing, so it may not subscribe.
    :param token_version: Of the agent token that authenticated the request.
    """

    app: Any
    principal_id: str | None
    read_only: bool
    token_version: int | None = None

    def signed_in_credential(self) -> str | None:
        """The credential at sign-in, ``None`` when sign-in does not capture one."""
        if self.token_version is not None:
            return str(self.token_version)
        return account_generation(self.principal_id) if self.principal_id is not None else None


def declares_extension(capabilities: object) -> bool:
    """Whether client *capabilities* include the Events extension."""
    extensions = capabilities.get("extensions") if isinstance(capabilities, Mapping) else None
    return isinstance(extensions, Mapping) and isinstance(extensions.get(EXTENSION), Mapping)


def requested(params: Mapping[str, Any]) -> bool:
    """Whether a ``2026-07-28`` request declares the extension and the switch is on."""
    meta = params.get("_meta")
    return (
        isinstance(meta, Mapping) and declares_extension(meta.get(_CAPABILITIES_KEY)) and enabled()
    )


def add_capability(result: dict[str, Any]) -> dict[str, Any]:
    """Advertise the extension in an ``initialize`` or ``server/discover`` result."""
    result["capabilities"]["extensions"] = {EXTENSION: {}}
    return result


def discover_result(initialized: Mapping[str, Any], versions: tuple[str, ...]) -> dict[str, Any]:
    """Build ``server/discover`` from what ``initialize`` answers."""
    return add_capability(
        {
            "supportedVersions": list(versions),
            "capabilities": dict(initialized["capabilities"]),
            "instructions": initialized["instructions"],
            "_meta": {"io.modelcontextprotocol/serverInfo": initialized["serverInfo"]},
        }
    )


def complete_result(method: str, result: Any) -> Any:
    """Add the fields ``2026-07-28`` requires in a result."""
    if not isinstance(result, dict):
        return result
    completed = {"resultType": "complete", **result}
    if method in _CACHEABLE:
        completed |= {"ttlMs": _CACHE_TTL_MS, "cacheScope": "private"}
    return completed


def check_headers(headers: Mapping[str, str], method: str, params: Mapping[str, Any]) -> None:
    """Hold an ``events/*`` request to the headers a proxy may have routed it by.

    :raises EventsError: ``HeaderMismatch`` for a missing or different header.
    """
    expected = {"Mcp-Method": method}
    if method != "events/list":
        expected["Mcp-Name"] = params.get("name", "")
    for header, value in expected.items():
        if _decoded_header(headers.get(header)) != value:
            raise EventsError(
                HEADER_MISMATCH, f"{header} does not match the request body", status=400
            )


def _decoded_header(value: str | None) -> str | None:
    if value is None or not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    try:
        return base64.b64decode(value[9:-2], validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None


async def handle(caller: EventsCaller, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
    """Answer one ``events/*`` request.

    :raises EventsError: The JSON-RPC error to send.
    """
    import asyncio

    from omnigent.server import mcp_event_webhooks

    if method == "events/list":
        return await asyncio.to_thread(_list, caller)
    if method == "events/poll":
        return await asyncio.to_thread(_poll, caller, params)
    if method == "events/subscribe":
        return await mcp_event_webhooks.subscribe(caller, params)
    if method == "events/unsubscribe":
        return await asyncio.to_thread(mcp_event_webhooks.unsubscribe, caller, params)
    if method == "events/stream":
        raise unsupported_delivery("push")
    raise EventsError(-32601, f"Method not found: {method}", status=404)


def unsupported_delivery(mode: str) -> EventsError:
    """The error for a delivery mode this server does not offer to the caller."""
    return EventsError(
        UNSUPPORTED,
        f"Delivery mode {mode} is not supported",
        data={"feature": "deliveryMode", "value": mode},
    )


def _list(caller: EventsCaller) -> dict[str, Any]:
    from omnigent.server.mcp_event_webhooks import offered_to

    delivery = ["poll", "webhook"] if offered_to(caller) else ["poll"]
    return {"events": [describe(definition, delivery) for definition in EVENT_DEFINITIONS]}


@dataclass(frozen=True)
class EventFilter:
    """The validated ``name`` and ``arguments`` of a request."""

    name: str
    project_id: str | None
    session_id: str | None

    def matches(self, event: LoggedEvent) -> bool:
        return self.project_id in (None, event.project_id) and self.session_id in (
            None,
            event.session_id,
        )


def parse_filter(params: Mapping[str, Any]) -> EventFilter:
    """Read ``name`` and ``arguments``.

    :raises EventsError: ``NotFound`` for an unknown event, else invalid params.
    """
    name = params.get("name")
    if not isinstance(name, str) or not name:
        raise EventsError(INVALID_PARAMS, "name is required")
    if name not in EVENTS_BY_NAME:
        raise EventsError(NOT_FOUND, f"Unknown event: {name[:64]}", data={"kind": "event"})
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, Mapping) or set(arguments) - {"project_id", "session_id"}:
        raise EventsError(INVALID_PARAMS, "arguments may only hold project_id and session_id")
    ids: dict[str, str | None] = {"project_id": None, "session_id": None}
    for key, value in arguments.items():
        bare = normalize_uuid(value) if isinstance(value, str) else None
        if bare is None or len(bare) != 32:
            raise EventsError(INVALID_PARAMS, f"arguments.{key} must be an id")
        ids[key] = bare
    return EventFilter(name, ids["project_id"], ids["session_id"])


def authorize(caller: EventsCaller, wanted: EventFilter) -> Access:
    """Resolve the caller's rights and refuse a project or session it may not see.

    An id that does not exist is refused the same way.
    """
    viewer = viewer_for(caller.app, caller.principal_id)
    if viewer is None:
        raise EventsError(FORBIDDEN, "Not allowed")
    if caller.signed_in_credential() not in (None, viewer.credential):
        raise EventsError(FORBIDDEN, "The credentials were replaced; sign in again")
    access = Access(caller.app, viewer)
    if wanted.project_id is not None and not access.reads_project(wanted.project_id):
        raise EventsError(FORBIDDEN, "Not allowed for this project")
    if wanted.session_id is not None and not access.reads_session(wanted.session_id):
        raise EventsError(FORBIDDEN, "Not allowed for this session")
    return access


def parse_cursor(params: Mapping[str, Any]) -> int | None:
    """The position a cursor stands for; ``None`` starts from now."""
    cursor = params.get("cursor")
    if cursor is None:
        return None
    if not isinstance(cursor, str):
        raise EventsError(INVALID_PARAMS, "cursor must be a string")
    if cursor.isascii() and cursor.isdigit() and len(cursor) < 19:
        return int(cursor)
    return _LOST_CURSOR


def parse_max_age_us(params: Mapping[str, Any]) -> int | None:
    """``maxAgeMs`` in microseconds."""
    value = optional_int(params, "maxAgeMs", minimum=0)
    return None if value is None else min(value, 10**12) * 1000


def optional_int(params: Mapping[str, Any], key: str, *, minimum: int) -> int | None:
    """An optional integer parameter of at least *minimum*."""
    value = params.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise EventsError(INVALID_PARAMS, f"{key} must be an integer of at least {minimum}")
    return value


def _poll(caller: EventsCaller, params: Mapping[str, Any]) -> dict[str, Any]:
    wanted = parse_filter(params)
    after, max_age_us = parse_cursor(params), parse_max_age_us(params)
    limit = min(optional_int(params, "maxEvents", minimum=1) or _MAX_EVENTS, _MAX_EVENTS)
    access = authorize(caller, wanted)
    store = store_for()
    if store is None:
        raise EventsError(-32603, "The event log is not available")
    if after is None:
        return _poll_result([], store.head(), truncated=False, more=False)
    page = store.read(
        wanted.name, after=after, max_age_us=max_age_us, now_us=now_epoch_us(), limit=SCAN_LIMIT
    )
    found: list[LoggedEvent] = []
    for event in page.events:
        if not wanted.matches(event) or not access.allows(event):
            continue
        if len(found) == limit:
            # The rest of the page is read again from the last event sent.
            return _poll_result(found, found[-1].sequence, truncated=page.truncated, more=True)
        found.append(event)
    return _poll_result(found, page.cursor, truncated=page.truncated, more=page.more)


def _poll_result(
    events: list[LoggedEvent], cursor: int, *, truncated: bool, more: bool
) -> dict[str, Any]:
    return {
        "events": [occurrence(event) for event in events],
        "cursor": str(cursor),
        "truncated": truncated,
        "hasMore": more,
        "nextPollMs": 0 if more else _NEXT_POLL_MS,
    }


def occurrence(event: LoggedEvent) -> dict[str, Any]:
    """One ``EventOccurrence``."""
    stamp = datetime.fromtimestamp(event.created_at / 1_000_000, UTC)
    return {
        "eventId": event.event_id,
        "name": event.name,
        "timestamp": stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "data": event.data,
        "_meta": {"omnigent/untrusted": True},
    }
