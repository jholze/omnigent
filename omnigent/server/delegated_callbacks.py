"""Callbacks that a delegated orchestrator set for another bot.

A callback gets the events of every project its account reaches. When a scope
change adds a project the orchestrator cannot reach, or takes one from the
orchestrator, the callback it set must not carry that project's events to it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.orm import Session

from omnigent.db.utils import now_epoch_us
from omnigent.server import bot_push
from omnigent.server.agent_onboarding import audit_identity, scope_covers
from omnigent.stores.bot_push_store import BotPushStore
from omnigent.stores.onboarding_store import (
    AccountRef,
    OnboardingRecord,
    OnboardingStore,
    append_audit,
)

_logger = logging.getLogger(__name__)

CALLBACK_REGISTERED = "callback_registered"
CALLBACK_CLEARED = "callback_cleared"


@dataclass(frozen=True)
class DelegatedCallback:
    """The current callback of an account, set by another agent account."""

    record: OnboardingRecord
    setter_principal: str
    setter: AccountRef | None
    url: str


def delegated_callback(
    store: OnboardingStore, pushes: BotPushStore, account: AccountRef
) -> DelegatedCallback | None:
    """Who set the current callback, or ``None`` when no delegate did."""
    target = pushes.get_account(account.id)
    if target is None or not target.webhook_url:
        return None
    found = store.latest_callback_audit(
        account.id,
        action=CALLBACK_REGISTERED,
        fingerprint=bot_push.callback_fingerprint(target.callback_type, target.webhook_url),
    )
    if found is None:
        return None
    record, entry = found
    if entry.actor_kind != "agent_account" or entry.actor_id == account.principal_id:
        return None
    setter = store.account_by_principal(entry.actor_id)
    return DelegatedCallback(record, entry.actor_id, setter, target.webhook_url)


def clear_delegated_callback(
    pushes: BotPushStore,
    account: AccountRef,
    found: DelegatedCallback,
    *,
    actor_kind: str,
    actor_id: str,
) -> bool:
    """Clear *found* unless the callback changed meanwhile, and audit it."""

    def audit(session: Session) -> None:
        append_audit(
            session,
            found.record,
            at=now_epoch_us(),
            actor_kind=actor_kind,
            actor_id=actor_id,
            action=CALLBACK_CLEARED,
            detail={**audit_identity(account), "set_by": found.setter_principal},
        )

    if not pushes.clear_callback(account.id, webhook_url=found.url, also=audit):
        return False
    _logger.info("cleared a delegated callback account=%s", account.id)
    return True


def drop_unreachable_callbacks(location: str, account_id: str, changed_by: str) -> list[str]:
    """Clear delegated callbacks that the new scope of *account_id* no longer allows.

    Covers the callback of the account and the ones it set for others.

    :returns: The ids of the accounts whose callback was cleared.
    """
    store, pushes = OnboardingStore(location), bot_push.store_for(location)
    changed = store.account_by_id(account_id)
    if changed is None or pushes is None:
        return []
    cleared: list[str] = []
    for account in store.accounts_of_owner(changed.owner_id):
        found = delegated_callback(store, pushes, account)
        if found is None:
            continue
        if account.id != changed.id and found.setter_principal != changed.principal_id:
            continue
        if found.setter is not None and scope_covers(found.setter, account):
            continue
        if clear_delegated_callback(
            pushes, account, found, actor_kind="user", actor_id=changed_by
        ):
            cleared.append(account.id)
    return cleared
