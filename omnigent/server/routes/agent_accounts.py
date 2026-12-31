"""Agent-account management routes.

One set of handlers is registered twice: on an ungated router at
``/v1/agent-accounts`` (FR-112), and on the team-chat router at
``/v1/chat/agent-accounts``, which keeps the chat router's feature gate.
Agent accounts authenticate ``/mcp`` and are not a chat feature, so this
module never reads a feature flag.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, StrictBool, model_validator

from omnigent.debug_logging import add_audit_attrs
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.agent_account_tokens import (
    agent_account_secret,
    derive_webhook_secret,
    webhook_host,
    webhook_url_rejected,
)
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.chat_access import principal_kind
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores.bot_push_store import BotPushStore, PushAccount
from omnigent.stores.chat_store import (
    AccountStatus,
    AgentAccountLimits,
    ChatAgentAccount,
    ChatStore,
)

_HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
_PROJECT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_CALLBACK_AUTH_MAX_LENGTH = 2048

# Same names as ``mcp_tool_meta.MCP_PRESETS``.
McpPreset = Literal["lead", "observer", "admin"]
CallerResolver = Callable[[Request], str]
AuditAttrs = Callable[..., None]


class AgentAccountBody(BaseModel):
    """``POST /v1/agent-accounts``."""

    display_name: str
    handle: str
    webhook_url: str | None = None
    # Allowed project ids. Omitted or null is unscoped; an empty list is 400.
    project_ids: list[str] | None = None
    # MCP role preset. Omitted or null keeps the full tool catalog.
    mcp_preset: McpPreset | None = None
    approval_member: StrictBool = True


class AgentAccountScopeBody(BaseModel):
    """``PATCH /v1/agent-accounts/{id}``. Pass at least one field.

    An omitted field keeps its value. ``project_ids``: a list scopes the
    account; an explicit ``null`` removes the scope; an empty list is 400.
    ``mcp_preset``: a role preset, or ``null`` for the full tool catalog.
    """

    project_ids: list[str] | None = None
    mcp_preset: McpPreset | None = None
    approval_member: StrictBool = True

    @model_validator(mode="after")
    def _require_a_field(self) -> AgentAccountScopeBody:
        if not self.model_fields_set:
            raise ValueError("pass project_ids, mcp_preset or approval_member")
        return self


class AgentAccountResponse(BaseModel):
    """An agent account. The raw token is not repeated on this object."""

    id: str
    principal_id: str
    owner_id: str
    display_name: str
    handle: str
    token_prefix: str
    secret_version: int
    # Allowed project ids, or null when the account is unscoped.
    project_ids: list[str] | None = None
    # MCP role preset, or null when the account sees the full tool catalog.
    mcp_preset: str | None = None
    approval_member: bool


class AgentAccountCreatedResponse(BaseModel):
    """``POST /v1/agent-accounts``. Token and webhook secret are shown once."""

    account: AgentAccountResponse
    token: str
    webhook_secret: str


class CallbackAuthBody(BaseModel):
    """``PATCH /v1/agent-accounts/{id}/callback-auth``."""

    callback_auth: str
    callback_url: str


class AgentAccountRotatedResponse(BaseModel):
    """``POST /v1/agent-accounts/{id}/rotate``. The previous token is dead."""

    account: AgentAccountResponse
    token: str
    webhook_secret: str


def resolve_caller(request: Request, auth_provider: AuthProvider | None) -> str:
    """Resolve the caller principal, falling back to the local user.

    An in-process call from ``/mcp`` authenticates as the owner; the agent
    account the auth branch stored as ``mcp_actor`` is returned instead.

    :raises OmnigentError: 401 when multi-user auth is active but the
        request carries no identity.
    """
    actor = request.scope.get("mcp_actor")
    if request.scope.get("mcp_inprocess") is True and isinstance(actor, str) and actor:
        return actor
    user_id = require_user(request, auth_provider)
    return user_id if user_id is not None else RESERVED_USER_LOCAL


def _require_human(caller: str) -> None:
    """Refuse agent accounts on routes that mint or rotate credentials."""
    if principal_kind(caller) == "agent_account":
        raise OmnigentError(
            "agent accounts cannot manage agent accounts",
            code=ErrorCode.FORBIDDEN,
        )


def _validate_display_name(value: str) -> str:
    """Trim a display name to the 1–40 character rule (FR-061)."""
    trimmed = value.strip()
    if not trimmed or len(trimmed) > 40 or "\u0000" in trimmed:
        raise OmnigentError("display_name must be 1-40 characters", code=ErrorCode.INVALID_INPUT)
    return trimmed


def _validate_handle(value: str) -> str:
    """Require a lowercase handle of 2–40 characters (FR-061)."""
    if not _HANDLE_RE.fullmatch(value):
        raise OmnigentError(
            "handle must match ^[a-z0-9][a-z0-9-]{1,39}$",
            code=ErrorCode.INVALID_INPUT,
        )
    return value


def _agent_account_response(account: ChatAgentAccount) -> AgentAccountResponse:
    """Wire shape of an agent account. The raw token is never included."""
    return AgentAccountResponse(
        id=account.id,
        principal_id=account.principal_id,
        owner_id=account.owner_id,
        display_name=account.display_name,
        handle=account.handle,
        token_prefix=account.token_prefix,
        secret_version=account.secret_version,
        project_ids=list(account.project_ids) if account.project_ids is not None else None,
        mcp_preset=account.mcp_preset,
        approval_member=account.approval_member,
    )


def _validate_project_ids(raw: list[str] | None) -> tuple[str, ...] | None:
    """Normalize an allow-list. ``None`` stays unscoped (FR-111).

    :raises OmnigentError: 400 for an empty list, 404 for a malformed id.
    """
    if raw is None:
        return None
    if not raw:
        raise OmnigentError(
            "project_ids must not be empty; send null to remove the scope",
            code=ErrorCode.INVALID_INPUT,
        )
    normalized = tuple(sorted({item.strip().lower() for item in raw}))
    if any(not _PROJECT_ID_RE.fullmatch(item) for item in normalized):
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    return normalized


def validate_callback_auth(raw: str) -> str:
    """Require a printable ASCII Bearer value without surrounding spaces.

    :raises OmnigentError: 400. The message never repeats the value.
    """
    if not raw or not raw.strip():
        raise OmnigentError("callback_auth must not be empty", code=ErrorCode.INVALID_INPUT)
    if len(raw) > _CALLBACK_AUTH_MAX_LENGTH:
        raise OmnigentError(
            f"callback_auth exceeds maximum length of {_CALLBACK_AUTH_MAX_LENGTH}",
            code=ErrorCode.INVALID_INPUT,
        )
    if raw != raw.strip() or any(not 32 <= ord(char) <= 126 for char in raw):
        raise OmnigentError("callback_auth is invalid", code=ErrorCode.INVALID_INPUT)
    return raw


def _require_agent_secret() -> None:
    """Refuse account minting when the HMAC secret is unset (FR-061)."""
    if agent_account_secret() is None:
        raise OmnigentError(
            "agent accounts are not configured",
            code=ErrorCode.AGENT_ACCOUNTS_UNCONFIGURED,
        )


def _default_audit_attrs(**attrs: object) -> None:
    """Forward to :func:`add_audit_attrs`, looked up at call time."""
    add_audit_attrs(**attrs)


def register_agent_account_routes(
    router: APIRouter,
    chat_store: ChatStore,
    *,
    base_path: str,
    resolve_caller: CallerResolver,
    audit_attrs: AuditAttrs = _default_audit_attrs,
) -> None:
    """Register list, create, rotate, scope PATCH, revoke, and delete on *router*.

    :param base_path: Collection path relative to the router prefix,
        e.g. ``/agent-accounts``.
    :param resolve_caller: Maps a request to the caller principal.
    :param audit_attrs: Sink for audit attributes. Never receives the
        token, webhook secret, or webhook URL.
    """

    def _audit_account(
        action: str,
        *,
        account_id: str | None,
        owner_id: str,
        outcome: str,
        **extra: str | None,
    ) -> None:
        """Record an account change without the token, secret, or webhook URL.

        A request has one audit row, so a second call would replace the first.
        """
        audit_attrs(
            action=action, account_id=account_id, owner_id=owner_id, outcome=outcome, **extra
        )

    @router.get(base_path, response_model=list[AgentAccountResponse])
    async def list_agent_accounts(request: Request) -> list[AgentAccountResponse]:
        """List active agent accounts owned by the caller."""
        caller = resolve_caller(request)
        _require_human(caller)
        accounts = await asyncio.to_thread(chat_store.list_active_agent_accounts)
        owned = [account for account in accounts if account.owner_id == caller]
        return [_agent_account_response(account) for account in owned]

    @router.post(base_path, response_model=AgentAccountCreatedResponse, status_code=201)
    async def create_agent_account(
        request: Request, body: AgentAccountBody
    ) -> AgentAccountCreatedResponse:
        """Mint an agent account. The raw ``ogc_`` token is returned once."""
        caller = resolve_caller(request)
        _require_human(caller)
        _require_agent_secret()
        display_name = _validate_display_name(body.display_name)
        handle = _validate_handle(body.handle)
        project_ids = _validate_project_ids(body.project_ids)
        webhook = (body.webhook_url or "").strip()
        # Omitted or null is stored empty; only a provided URL is SSRF-checked.
        if webhook and await asyncio.to_thread(webhook_url_rejected, webhook):
            raise OmnigentError("webhook_url is invalid", code=ErrorCode.INVALID_WEBHOOK)
        result = await asyncio.to_thread(
            chat_store.create_agent_account,
            caller,
            display_name,
            handle,
            webhook_url=webhook,
            project_ids=project_ids,
            mcp_preset=body.mcp_preset,
            approval_member=body.approval_member,
        )
        if result.status is AccountStatus.HANDLE_TAKEN:
            raise OmnigentError("handle already exists", code=ErrorCode.CONFLICT)
        if result.status is AccountStatus.MEMBERSHIP_DISABLED:
            raise OmnigentError("Approval membership is disabled", code=ErrorCode.CONFLICT)
        if result.status is AccountStatus.PROJECT_NOT_FOUND:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if result.status is AccountStatus.LIMIT:
            _audit_account(
                "chat.agent_account.create",
                account_id=None,
                owner_id=caller,
                outcome="agent_account_limit",
            )
            raise OmnigentError(
                "agent account limit reached",
                code=ErrorCode.AGENT_ACCOUNT_LIMIT,
            )
        if result.issue is None:
            raise OmnigentError("agent account was not created", code=ErrorCode.INTERNAL_ERROR)
        account = result.issue.account
        _audit_account(
            "chat.agent_account.create",
            account_id=account.id,
            owner_id=caller,
            outcome="created",
            mcp_preset=account.mcp_preset,
        )
        return AgentAccountCreatedResponse(
            account=_agent_account_response(account),
            token=result.issue.token,
            webhook_secret=derive_webhook_secret(account.id, account.secret_version),
        )

    @router.post(
        base_path + "/{account_id}/rotate",
        response_model=AgentAccountRotatedResponse,
    )
    async def rotate_agent_account(
        request: Request, account_id: str
    ) -> AgentAccountRotatedResponse:
        """Rotate the token. The previous ``ogc_`` value returns 401."""
        caller = resolve_caller(request)
        _require_human(caller)
        _require_agent_secret()
        result = await asyncio.to_thread(chat_store.rotate_agent_token, account_id, caller)
        if result.status is AccountStatus.NOT_FOUND:
            raise OmnigentError("agent account not found", code=ErrorCode.NOT_FOUND)
        if result.status is AccountStatus.REVOKED_ACCOUNT:
            raise OmnigentError("agent account is revoked", code=ErrorCode.CONFLICT)
        if result.issue is None:
            raise OmnigentError("agent token was not issued", code=ErrorCode.INTERNAL_ERROR)
        account = result.issue.account
        _audit_account(
            "chat.agent_account.rotate",
            account_id=account.id,
            owner_id=caller,
            outcome="rotated",
        )
        return AgentAccountRotatedResponse(
            account=_agent_account_response(account),
            token=result.issue.token,
            webhook_secret=derive_webhook_secret(account.id, account.secret_version),
        )

    @router.patch(base_path + "/{account_id}", response_model=AgentAccountResponse)
    async def update_agent_account_scope(
        request: Request, account_id: str, body: AgentAccountScopeBody
    ) -> AgentAccountResponse:
        """Update project scope, MCP role preset or approval membership.

        Omitted fields keep their values. Setting ``approval_member`` to false
        excludes the account from approvals without changing push subscriptions.

        ``[]`` is 400. A project the caller does not own is 404. ``null``
        returns the account to unscoped owner rights. A callback that a delegated
        orchestrator set is cleared when that orchestrator does not reach the new scope.
        That happens after the scope is stored; after a 500, send the request again.
        """
        caller = resolve_caller(request)
        _require_human(caller)
        limits: AgentAccountLimits = {}
        if "project_ids" in body.model_fields_set:
            limits["project_ids"] = _validate_project_ids(body.project_ids)
        if "approval_member" in body.model_fields_set:
            limits["approval_member"] = body.approval_member
        if "mcp_preset" in body.model_fields_set:
            limits["mcp_preset"] = body.mcp_preset
        if not _PROJECT_ID_RE.fullmatch(account_id):
            raise OmnigentError("agent account not found", code=ErrorCode.NOT_FOUND)
        result = await asyncio.to_thread(
            chat_store.update_agent_account_limits, account_id, caller, **limits
        )
        if result.status is AccountStatus.NOT_FOUND:
            raise OmnigentError("agent account not found", code=ErrorCode.NOT_FOUND)
        if result.status is AccountStatus.REVOKED_ACCOUNT:
            raise OmnigentError("agent account is revoked", code=ErrorCode.CONFLICT)
        if result.status is AccountStatus.MEMBERSHIP_DISABLED:
            raise OmnigentError("Approval membership is disabled", code=ErrorCode.CONFLICT)
        if result.status is AccountStatus.PROJECT_NOT_FOUND:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if result.account is None:
            raise OmnigentError("agent account was not updated", code=ErrorCode.INTERNAL_ERROR)
        preset = (limits["mcp_preset"] or "cleared") if "mcp_preset" in limits else None
        if "project_ids" in limits:
            action = "chat.agent_account.scope"
            outcome = "scoped" if limits["project_ids"] is not None else "unscoped"
        elif "approval_member" in limits:
            action = "chat.agent_account.approval_member"
            outcome = "enabled" if limits["approval_member"] else "disabled"
        else:
            action, outcome = "chat.agent_account.mcp_preset", "updated"
        _audit_account(
            action,
            account_id=result.account.id,
            owner_id=caller,
            outcome=outcome,
            mcp_preset=preset,
            approval_member=str(limits["approval_member"])
            if "approval_member" in limits
            else None,
        )
        if "project_ids" in limits:
            from omnigent.server.delegated_callbacks import drop_unreachable_callbacks

            location_uri = chat_store.storage_location
            await asyncio.to_thread(drop_unreachable_callbacks, location_uri, account_id, caller)
        return _agent_account_response(result.account)

    async def _revoke(caller: str, account_id: str) -> None:
        result = await asyncio.to_thread(chat_store.revoke_agent_account, account_id, caller)
        if result.status is AccountStatus.NOT_FOUND:
            raise OmnigentError("agent account not found", code=ErrorCode.NOT_FOUND)
        if result.status is not AccountStatus.REVOKED:
            raise OmnigentError("agent account was not revoked", code=ErrorCode.INTERNAL_ERROR)
        _audit_account(
            "chat.agent_account.revoke",
            account_id=account_id,
            owner_id=caller,
            outcome="revoked",
        )

    @router.post(base_path + "/{account_id}/revoke", status_code=204)
    async def revoke_agent_account(request: Request, account_id: str) -> None:
        """Revoke the account. Its current token returns 401."""
        caller = resolve_caller(request)
        _require_human(caller)
        await _revoke(caller, account_id)

    @router.delete(base_path + "/{account_id}", status_code=204)
    async def delete_agent_account(request: Request, account_id: str) -> None:
        """Revoke the account (FR-064). A non-owner receives 404."""
        caller = resolve_caller(request)
        _require_human(caller)
        await _revoke(caller, account_id)

    register_bot_push_routes(
        router,
        chat_store,
        base_path=base_path,
        resolve_caller=resolve_caller,
        audit_attrs=audit_attrs,
    )


def _push_store(chat_store: ChatStore) -> BotPushStore:
    from omnigent.server import bot_push

    location_uri = chat_store.storage_location
    store = bot_push.store_for(location_uri)
    if store is None:
        raise OmnigentError("bot push is not available", code=ErrorCode.NOT_FOUND)
    return store


async def _is_admin(request: Request, caller: str) -> bool:
    from omnigent.server.auth import local_single_user_enabled

    if principal_kind(caller) == "agent_account" or local_single_user_enabled():
        return False
    permission_store = getattr(request.app.state, "permission_store", None)
    is_admin = getattr(permission_store, "is_admin", None)
    if not callable(is_admin):
        return False
    return bool(await asyncio.to_thread(is_admin, caller))


async def _accessible_account(
    request: Request, store: BotPushStore, caller: str, account_id: str
) -> PushAccount:
    """Resolve ``self`` and check access: the bot itself, its owner, or an admin.

    Anything else is 404, so account ids are not probeable.
    """
    if account_id == "self":
        own = request.scope.get("mcp_account_id")
        if not isinstance(own, str) or not own:
            raise OmnigentError("agent account not found", code=ErrorCode.NOT_FOUND)
        account_id = own
    account = None
    if _PROJECT_ID_RE.fullmatch(account_id):
        account = await asyncio.to_thread(store.get_account, account_id)
    if account is None:
        raise OmnigentError("agent account not found", code=ErrorCode.NOT_FOUND)
    if caller in (account.principal_id, account.owner_id):
        return account
    if await _is_admin(request, caller):
        return account
    raise OmnigentError("agent account not found", code=ErrorCode.NOT_FOUND)


def register_bot_push_routes(
    router: APIRouter,
    chat_store: ChatStore,
    *,
    base_path: str,
    resolve_caller: CallerResolver,
    audit_attrs: AuditAttrs = _default_audit_attrs,
) -> None:
    """Delivery log, retry, and push-secret rotation (ADR-0012 3.7).

    A bot sees only its own account (``self`` or its id); an owner sees the
    accounts it owns; an admin sees every account. No payloads or secrets are
    listed. The rotated secret is returned once and never audited.
    """

    @router.get(base_path + "/deliveries")
    async def list_all_deliveries(request: Request, limit: int = 100) -> dict[str, object]:
        """Deliveries of every account the caller may see."""
        caller = resolve_caller(request)
        store = _push_store(chat_store)
        account_ids: list[str] | None
        if principal_kind(caller) == "agent_account":
            own = request.scope.get("mcp_account_id")
            account_ids = [own] if isinstance(own, str) and own else []
        elif await _is_admin(request, caller):
            account_ids = None
        else:
            accounts = await asyncio.to_thread(chat_store.list_active_agent_accounts)
            account_ids = [account.id for account in accounts if account.owner_id == caller]
        rows = await asyncio.to_thread(store.list_deliveries, account_ids=account_ids, limit=limit)
        return {"data": [row.log_view() for row in rows]}

    @router.get(base_path + "/{account_id}/deliveries")
    async def list_account_deliveries(
        request: Request, account_id: str, limit: int = 100
    ) -> dict[str, object]:
        """Delivery log of one account: event, status, attempts, last code, next attempt."""
        caller = resolve_caller(request)
        store = _push_store(chat_store)
        account = await _accessible_account(request, store, caller, account_id)
        rows = await asyncio.to_thread(
            store.list_deliveries, account_ids=[account.account_id], limit=limit
        )
        return {
            "account_id": account.account_id,
            "callback_type": account.callback_type or "omnigent_signed",
            "callback_configured": bool(account.webhook_url),
            "data": [row.log_view() for row in rows],
        }

    @router.post(base_path + "/{account_id}/deliveries/{event_id}/retry")
    async def retry_delivery(
        request: Request, account_id: str, event_id: str
    ) -> dict[str, object]:
        """Move a dead-lettered delivery back to pending."""
        from omnigent.db.utils import now_epoch_us
        from omnigent.server.bot_push import request_delivery

        caller = resolve_caller(request)
        store = _push_store(chat_store)
        account = await _accessible_account(request, store, caller, account_id)
        retried = await asyncio.to_thread(
            store.retry, event_id, account_ids=[account.account_id], now_us=now_epoch_us()
        )
        if not retried:
            raise OmnigentError("no dead-lettered delivery with that id", code=ErrorCode.NOT_FOUND)
        request_delivery()
        audit_attrs(
            action="chat.agent_account.push_retry",
            account_id=account.account_id,
            owner_id=account.owner_id,
            outcome="retried",
        )
        return {"event_id": event_id, "status": "pending"}

    @router.post(base_path + "/{account_id}/push-secret/rotate")
    async def rotate_push_secret(request: Request, account_id: str) -> dict[str, object]:
        """Issue a new signing secret, shown once; the old one signs during the overlap."""
        from omnigent.db.utils import now_epoch_us
        from omnigent.server import bot_push
        from omnigent.server.agent_account_tokens import derive_push_secret

        caller = resolve_caller(request)
        store = _push_store(chat_store)
        account = await _accessible_account(request, store, caller, account_id)
        if caller not in (account.principal_id, account.owner_id):
            raise OmnigentError("agent account not found", code=ErrorCode.NOT_FOUND)
        _require_agent_secret()
        version = await asyncio.to_thread(
            store.rotate_push_secret, account.account_id, now_us=now_epoch_us()
        )
        if version is None:
            raise OmnigentError("agent account is revoked", code=ErrorCode.CONFLICT)
        audit_attrs(
            action="chat.agent_account.push_secret_rotate",
            account_id=account.account_id,
            owner_id=account.owner_id,
            outcome="rotated",
        )
        return {
            "account_id": account.account_id,
            "signing_secret": derive_push_secret(account.account_id, version),
            "signing_secret_version": version,
            "previous_valid_seconds": bot_push.settings().rotation_overlap_seconds,
        }

    @router.patch(
        base_path + "/{account_id}/callback-auth",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": CallbackAuthBody.model_json_schema()}},
            }
        },
    )
    async def set_callback_auth(request: Request, account_id: str) -> dict[str, object]:
        """Store the grokbot_routine Bearer token for an account (owner/human only).

        The token is encrypted before storage and is never returned or logged.
        """
        from omnigent.server.agent_account_tokens import encrypt_callback_auth

        caller = resolve_caller(request)
        _require_human(caller)
        store = _push_store(chat_store)
        account = await _accessible_account(request, store, caller, account_id)
        if caller != account.owner_id and not await _is_admin(request, caller):
            raise OmnigentError("agent account not found", code=ErrorCode.NOT_FOUND)
        try:
            body = CallbackAuthBody.model_validate(await request.json())
        except ValueError:
            raise OmnigentError(
                "callback_auth and callback_url must be strings", code=ErrorCode.INVALID_INPUT
            ) from None
        if not webhook_host(body.callback_url):
            raise OmnigentError("callback_url is invalid", code=ErrorCode.INVALID_WEBHOOK)
        if body.callback_url != account.webhook_url:
            raise OmnigentError(
                "callback_url does not match the account's current callback",
                code=ErrorCode.CONFLICT,
            )
        raw = validate_callback_auth(body.callback_auth)
        try:
            sealed = encrypt_callback_auth(account.account_id, raw, callback_url=body.callback_url)
        except RuntimeError as exc:
            raise OmnigentError(
                "callback_auth cannot be stored", code=ErrorCode.STORAGE_UNAVAILABLE
            ) from exc
        updated = await asyncio.to_thread(
            store.set_callback_auth,
            account.account_id,
            callback_url=body.callback_url,
            callback_auth=sealed,
        )
        if not updated:
            raise OmnigentError("agent account or callback changed", code=ErrorCode.CONFLICT)
        audit_attrs(
            action="chat.agent_account.callback_auth_set",
            account_id=account.account_id,
            owner_id=account.owner_id,
            outcome="stored",
        )
        return {"account_id": account.account_id, "callback_auth_stored": True}


def create_agent_accounts_router(
    chat_store: ChatStore,
    *,
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    """Build the ungated ``/v1/agent-accounts`` router (FR-112).

    An ``ogc_`` bearer never reaches these handlers: the auth middleware
    only accepts it on ``/mcp`` and ``/v1/chat/*``.

    :param chat_store: Store that owns agent accounts.
    :param auth_provider: Identifies the caller. ``None`` in single-user mode.
    """

    router = APIRouter()
    register_agent_account_routes(
        router,
        chat_store,
        base_path="/agent-accounts",
        resolve_caller=lambda request: resolve_caller(request, auth_provider),
    )
    return router
