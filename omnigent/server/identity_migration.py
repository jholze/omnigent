"""Provider-agnostic identity remap for the accounts → OIDC switch.

When a deployment moves from the ``accounts`` provider to ``oidc``, the
identity *key* changes: accounts keys a user by their chosen username
(``"alice"``, ``getpass.getuser()`` → ``"dhruv.gupta"``), while OIDC
keys them by the IdP-returned email (``"alice@example.com"``). Every
row that references a user id — permission grants, conversation
ownership-by-grant, comments, policies, invite/magic tokens, host
ownership — is keyed on the *old* string. A naive provider switch would
make the same human a brand-new principal: not admin, and unable to see
any of their own sessions.

This module rewrites those identity strings in one transaction so the
team keeps its admin and its data across the switch. It operates purely
on the relational tables (it does not import the accounts or OIDC
providers), so it works regardless of which provider originally wrote
the rows, and the same code migrates a Postgres or a SQLite deployment.

User-id-bearing columns rewritten (the full set as of this schema):

- ``users.id`` (the principal row — PK)
- ``session_permissions.user_id`` (FK → users.id; PK part)
- ``account_tokens.user_id`` and ``account_tokens.created_by``
- ``comments.created_by``
- ``policies.created_by``
- ``hosts.user_id`` (unique-constraint part)
- what a user owns: projects, agents, automations, saved workflows, memories in this
  database, preferences, Inbox items, MCP feedback signals and daily cost
- the project, automation and workflow shares they hold, and their part in tickets
- their chats: memberships, messages, mentions, read state and preferences

When a merge finds the same key on both sides, the new user's row wins; levels and daily
cost are combined, and a workflow with a used name gets a number. Automations left by an
earlier holder of the username end, and those bound to no registration are paused.

Google links (``google_identity_links``) are removed instead of rewritten; OIDC does not
use them. Connections are removed too, because their secret is encrypted for the old name,
and so are MCP event subscriptions. Agent accounts and device sign-ins of moved users are
revoked. Their owners connect and create new ones, and a revoked agent account keeps its
handle. The names in approval records and ticket history stay as they were.
Deleted users are never moved, and nobody is moved onto one. A new name without a user row
that still has data stored under it is refused; with ``force`` the moved user gets that
data, and its automations are paused.

Spaces are not moved: their ownership, shelves and authorship live in the space store
under the old username's registration, outside these tables. A user who holds space data
(owned spaces or a shelf) is refused before anything of
theirs changes, so the remap never strands it; the operator deletes or hands off those
spaces first. Comments and actions the user wrote on other people's spaces keep their
text but are no longer theirs to edit after a remap.

Ordering within a mapping is load-bearing: the new ``users`` row is
created first (so FK-bearing children can point at it), children are
repointed next, and the old ``users`` row is deleted last (so the
``ON DELETE CASCADE`` on ``session_permissions`` never fires against
grants we still need).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from itertools import count
from typing import Any, cast

from sqlalchemy import ColumnElement, Engine, and_, delete, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import InstrumentedAttribute, Session, aliased

from omnigent.db.account_authority import lock_account
from omnigent.db.db_models import (
    SqlAccountToken,
    SqlAgent,
    SqlChatAgentAccount,
    SqlChatChannel,
    SqlChatMember,
    SqlChatMention,
    SqlChatMessage,
    SqlChatRead,
    SqlChatThread,
    SqlChatUserPref,
    SqlComment,
    SqlConnection,
    SqlDeviceGrant,
    SqlGoogleIdentityLink,
    SqlHost,
    SqlInboxItem,
    SqlMcpEventSubscription,
    SqlMcpToolSignal,
    SqlMemory,
    SqlPolicy,
    SqlPreference,
    SqlProject,
    SqlProjectShare,
    SqlProjectTicket,
    SqlProjectTicketEvent,
    SqlScheduledTask,
    SqlScheduledTaskShare,
    SqlSessionPermission,
    SqlUser,
    SqlUserDailyCost,
    SqlWorkflow,
    SqlWorkflowShare,
    current_workspace_id,
)
from omnigent.db.enum_codecs import (
    encode_agent_kind,
    encode_memory_actor_type,
    encode_scheduled_task_state,
)
from omnigent.db.query_context import query_name_scope
from omnigent.entities.workflow import WORKFLOW_NAME_MAX_CHARS
from omnigent.server.auth import _RESERVED_USERS, level_rank
from omnigent.stores.space_store import NotFound, SpaceStore


def _lock_host_collisions_and_check_tombstones(
    session: Session,
    old_id: str,
    new_id: str,
) -> bool:
    """Lock same-name host collisions and detect cleanup tombstones."""
    old_host = aliased(SqlHost)
    new_host = aliased(SqlHost)
    collisions = session.execute(
        select(old_host, new_host)
        .join(
            new_host,
            and_(
                new_host.workspace_id == old_host.workspace_id,
                new_host.user_id == new_id,
                new_host.name == old_host.name,
            ),
        )
        .where(
            old_host.workspace_id == current_workspace_id(),
            old_host.user_id == old_id,
        )
        .with_for_update()
    ).all()
    return any(
        old_row.deleted_at is not None or new_row.deleted_at is not None
        for old_row, new_row in collisions
    )


@dataclass
class RemapReport:
    """What an identity remap did (or would do, for a dry run).

    :param mapping: The resolved ``old -> new`` identity map applied,
        e.g. ``{"alice": "alice@example.com"}``.
    :param per_table: Count of rows changed per table, e.g.
        ``{"users": 2, "session_permissions": 5, "comments": 1}``.
        Only tables that changed appear.
    :param skipped_missing: Old ids that had no ``users`` row (nothing
        to migrate), e.g. ``["ghost"]``.
    :param skipped_deleted: Old ids of deleted users, whose rows stay as
        they are, e.g. ``["former"]``.
    :param refused: ``old -> new`` pairs skipped because ``new`` already
        existed as a distinct user and ``force`` was not set, e.g.
        ``["alice -> bob@example.com"]``.
    :param refused_deleted: ``old -> new`` pairs skipped because ``new`` is a
        deleted user, also with ``force``.
    :param refused_leftovers: ``old -> new`` pairs skipped because ``new`` has no user
        row but data is stored under it, and ``force`` was not set.
    :param automations_ended: Automations of an earlier holder of a moved name.
    :param automations_paused: Automations paused because they belong to no account.
    :param refused_spaces: ``old -> new`` pairs skipped because ``old`` holds space
        data the remap cannot move, e.g. ``["alice -> alice@example.com"]``.
    :param committed: ``True`` if the transaction was committed,
        ``False`` for a dry run (changes rolled back).
    """

    mapping: dict[str, str]
    per_table: dict[str, int] = field(default_factory=dict)
    skipped_missing: list[str] = field(default_factory=list)
    skipped_deleted: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    refused_deleted: list[str] = field(default_factory=list)
    refused_leftovers: list[str] = field(default_factory=list)
    refused_spaces: list[str] = field(default_factory=list)
    automations_ended: int = 0
    automations_paused: int = 0
    committed: bool = False

    def _bump(self, table: str, n: int = 1) -> None:
        """Increment the per-table counter (internal helper).

        :param table: Table name key, e.g. ``"users"``.
        :param n: Amount to add (default 1).
        """
        if n:
            self.per_table[table] = self.per_table.get(table, 0) + n


def build_domain_mapping(engine: Engine, domain: str) -> dict[str, str]:
    """Build an ``old -> new`` map appending ``@domain`` to bare usernames.

    Reads every ``users`` row and maps each bare username (no ``@``) to
    ``username@domain``. Rows whose id already contains ``@`` (already
    an email) and the reserved sentinels (``"local"``, ``"__public__"``)
    are skipped — they need no remap. Deleted users are included, so that
    :func:`remap_identities` can report them as skipped.

    :param engine: SQLAlchemy engine bound to the target database.
    :param domain: Email domain to append, e.g. ``"example.com"``
        (a leading ``@`` is tolerated and stripped).
    :returns: The mapping, e.g. ``{"alice": "alice@example.com"}``.
    """
    domain = domain.lstrip("@").strip().lower()
    mapping: dict[str, str] = {}
    with (
        query_name_scope("omnigent.identity_migration.build_domain_mapping"),
        Session(engine) as session,
    ):
        ids = (
            session.execute(
                select(SqlUser.id).where(SqlUser.workspace_id == current_workspace_id())
            )
            .scalars()
            .all()
        )
    for uid in ids:
        if "@" in uid or uid in _RESERVED_USERS:
            continue
        mapping[uid] = f"{uid}@{domain}"
    return mapping


def _holds_space_data(user: SqlUser, space_store: SpaceStore | None, *, prune: bool) -> bool:
    """Whether *user* has space data a remap would strand.

    Their own spaces and shelf are in *space_store*, owned under their username's
    registration. The shelf counts only while it pins, shows or keeps hidden a space that still
    exists: unpinning, hiding and deleting a space leave its documents and IDs behind, and those
    strand nothing. Each check reads at most a few pages; more session documents than that count
    as holding data.
    """
    if space_store is None:
        return False
    from omnigent.db.account_authority import account_registration
    from omnigent.spaces.access import workspace_registration
    from omnigent.spaces.documents import ImmutableDocumentStore
    from omnigent.spaces.service import _STATE_STORE_LIMITS, SHELF_ROOT, SPACE_FOLDERS_MARKER
    from omnigent.stores.space_store import NotFound as SpaceNotFound

    registration = workspace_registration(account_registration(user.created_at))
    if space_store.owns_any(user.id, owner_registration=registration):
        return True
    files = space_store.user_files(user.id, owner_registration=registration)
    # What they keep for other people's spaces (drafts, viewer records, space sessions)
    # lives here too; a marker written before the first such folder says so in one read.
    # Their folders for their own spaces are counted with those spaces above.
    try:
        files.read_json(SPACE_FOLDERS_MARKER)
        return True
    except SpaceNotFound:
        pass
    shelf = ImmutableDocumentStore(
        space_store.user_files(user.id, owner_registration=registration),
        SHELF_ROOT,
        limits=_STATE_STORE_LIMITS,
    )
    try:

        def any_live(ids: list) -> bool:
            # Pins and session lists keep the IDs of spaces deleted since; only a space
            # still there would be stranded.
            wanted = [i for i in ids if isinstance(i, str)]
            return bool(wanted) and bool(space_store.get_many(wanted))

        pins = shelf.get("pins", "all")
        items = pins.value.get("items") if pins is not None else None
        if isinstance(items, list) and any_live(
            [item.get("id") for item in items if isinstance(item, dict)]
        ):
            return True
        # A session's document keeps the spaces hidden from it, so a live shown or hidden space
        # is data. A document naming no space still there is dead history: a run that prunes
        # removes it, and both kinds of run scan the same bounded pages, so a dry run predicts
        # the real one. Documents beyond the pages read count as holding data.
        cursor = None
        pruned = 0
        for _ in range(_SHELF_PAGES):
            page = shelf.list("sessions", limit=_SHELF_SESSIONS_PER_PAGE, cursor=cursor)
            for document in page.items:
                listed = [
                    space_id
                    for key in ("spaces", "hidden")
                    if isinstance(document.value.get(key), list)
                    for space_id in document.value[key]
                    if isinstance(space_id, str)
                ]
                if any_live(listed):
                    return True
                if prune and pruned < _SHELF_PRUNE_DOCUMENTS:
                    digest = hashlib.sha256(
                        f"{document.id}\n{document.version}".encode()
                    ).hexdigest()
                    shelf.delete(
                        "sessions",
                        document.id,
                        document.version,
                        "sessions-prune-" + digest[:32],
                        user.id,
                    )
                    pruned += 1
            cursor = page.next_cursor
            if cursor is None:
                return False
    except NotFound:
        return False
    return True


# A shelf's session documents a check reads: pages, and documents per page. A run removes at most
# _SHELF_PRUNE_DOCUMENTS dead ones; the rest are read past and refuse the remap until a later run.
_SHELF_PAGES = 10
_SHELF_SESSIONS_PER_PAGE = 50
_SHELF_PRUNE_DOCUMENTS = 500


def _bulk_repoint(
    session: Session,
    report: RemapReport,
    column: InstrumentedAttribute[Any],
    old_id: str,
    new_id: str,
    **also: object,
) -> None:
    """Point *column* from *old_id* to *new_id*, for a column no unique key contains."""
    model: Any = column.class_
    result = cast(
        CursorResult[tuple[object]],
        session.execute(
            update(model)
            .where(model.workspace_id == current_workspace_id(), column == old_id)
            .values({column.key: new_id, **also})
            .execution_options(synchronize_session=False)
        ),
    )
    report._bump(model.__tablename__, result.rowcount or 0)


def _repoint_unique(
    session: Session,
    report: RemapReport,
    column: InstrumentedAttribute[Any],
    other_keys: tuple[str, ...],
    old_id: str,
    new_id: str,
    merge: Callable[[Any, Any], None] | None = None,
    only: tuple[ColumnElement[bool], ...] = (),
) -> None:
    """Point *column* to *new_id*, where it is unique together with *other_keys*.

    *only* limits the rows that move. When both users have a row with the same key,
    the old one is removed after *merge(kept, removed)*.
    """
    model: Any = column.class_

    def rows(user_id: str) -> Sequence[Any]:
        return session.scalars(
            select(model).where(
                model.workspace_id == current_workspace_id(), column == user_id, *only
            )
        ).all()

    kept = {tuple(getattr(row, key) for key in other_keys): row for row in rows(new_id)}
    moved = rows(old_id)
    for row in moved:
        existing = kept.get(tuple(getattr(row, key) for key in other_keys))
        if existing is None:
            setattr(row, column.key, new_id)
            continue
        if merge is not None:
            merge(existing, row)
        session.delete(row)
    report._bump(model.__tablename__, len(moved))
    session.flush()


def _keep_higher_level(kept: Any, removed: Any) -> None:
    """Merge two grants on one resource."""
    kept.level = max(kept.level, removed.level)


def _add_daily_cost(kept: SqlUserDailyCost, removed: SqlUserDailyCost) -> None:
    """Merge two users' spending on one day."""
    kept.cost_usd += removed.cost_usd
    kept.ask_approved_usd = max(kept.ask_approved_usd, removed.ask_approved_usd)
    kept.updated_at = max(kept.updated_at, removed.updated_at)


def _rename_clashing_workflows(session: Session, old_id: str, new_id: str) -> None:
    """Number *old_id*'s workflows whose name *new_id* already uses."""

    def rows(user_id: str) -> Sequence[SqlWorkflow]:
        return session.scalars(
            select(SqlWorkflow).where(
                SqlWorkflow.workspace_id == current_workspace_id(),
                SqlWorkflow.user_id == user_id,
            )
        ).all()

    moving = rows(old_id)
    # Compared without case, as MySQL's unique key does.
    taken = {row.name.casefold() for row in rows(new_id)}
    used = taken | {row.name.casefold() for row in moving}
    for row in moving:
        if row.name.casefold() not in taken:
            continue
        for number in count(2):
            suffix = f"-{number}"
            name = row.name[: WORKFLOW_NAME_MAX_CHARS - len(suffix)] + suffix
            if name.casefold() not in used:
                break
        row.name = name
        used.add(name.casefold())
    session.flush()


def _has_leftovers(session: Session, user_id: str) -> bool:
    """Whether anything the move would hand over is stored under *user_id*."""
    workspace_id = current_workspace_id()
    for column, *only in (
        (SqlSessionPermission.user_id,),
        (SqlProject.user_id,),
        (SqlProjectTicket.owner_id,),
        (SqlProjectTicket.requested_by,),
        (SqlComment.created_by,),
        (SqlPolicy.created_by,),
        (SqlUserDailyCost.user_id,),
        (SqlAgent.created_by, SqlAgent.kind == encode_agent_kind("user")),
        (
            SqlScheduledTask.user_id,
            SqlScheduledTask.state != encode_scheduled_task_state("deleted"),
        ),
        (SqlScheduledTaskShare.user_id,),
        (SqlWorkflow.user_id,),
        (SqlWorkflowShare.user_id,),
        (SqlHost.user_id, SqlHost.deleted_at.is_(None)),
        (SqlPreference.user_id,),
        (SqlInboxItem.user_id,),
        (SqlMcpToolSignal.owner_key,),
        (SqlMemory.actor_id, SqlMemory.actor_type == encode_memory_actor_type("user")),
    ):
        model: Any = column.class_
        stored = select(column).where(model.workspace_id == workspace_id, column == user_id, *only)
        if session.scalars(stored.limit(1)).first() is not None:
            return True
    return False


def _pause_automations(session: Session, report: RemapReport, *only: ColumnElement[bool]) -> None:
    """Pause the automations that match *only* and skip their runs that have not started."""
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import skip_runs_not_started

    matching = (SqlScheduledTask.workspace_id == current_workspace_id(), *only)
    # A paused automation can also have a waiting "Run now" request.
    skip_runs_not_started(session, select(SqlScheduledTask.id).where(*matching))
    paused = cast(
        CursorResult[tuple[object]],
        session.execute(
            update(SqlScheduledTask)
            .where(*matching, SqlScheduledTask.state == encode_scheduled_task_state("active"))
            .values(state=encode_scheduled_task_state("paused"), next_run_at=None)
            .execution_options(synchronize_session=False)
        ),
    )
    report.automations_paused += paused.rowcount or 0


def _move_automations(
    session: Session,
    report: RemapReport,
    old_id: str,
    new_id: str,
    *,
    old_generation: str | None,
    new_generation: str | None,
) -> None:
    """Move *old_id*'s automations, and let only those of its own registration go on.

    Those of an earlier holder of the name end. Those bound to no registration, which
    may be anyone's, are paused.
    """
    bound = SqlScheduledTask.account_generation
    mine = (
        SqlScheduledTask.workspace_id == current_workspace_id(),
        SqlScheduledTask.user_id == old_id,
    )
    foreign = bound.is_not(None) if old_generation is None else bound != old_generation
    ended = cast(
        CursorResult[tuple[object]],
        session.execute(
            update(SqlScheduledTask)
            .where(
                *mine, foreign, SqlScheduledTask.state != encode_scheduled_task_state("deleted")
            )
            .values(state=encode_scheduled_task_state("deleted"), next_run_at=None)
            .execution_options(synchronize_session=False)
        ),
    )
    report.automations_ended += ended.rowcount or 0
    if old_generation is not None:
        _pause_automations(session, report, SqlScheduledTask.user_id == old_id, bound.is_(None))
    _bulk_repoint(
        session,
        report,
        SqlScheduledTask.user_id,
        old_id,
        new_id,
        account_generation=new_generation,
    )


def _move_owned_rows(session: Session, report: RemapReport, old_id: str, new_id: str) -> None:
    """Move what *old_id* owns, holds a grant on, or created to *new_id*."""
    for column in (
        SqlProject.user_id,
        SqlProjectShare.created_by,
        SqlProjectTicket.owner_id,
        SqlProjectTicket.requested_by,
        SqlProjectTicketEvent.user_id,
        SqlAgent.created_by,
        SqlComment.created_by,
        SqlPolicy.created_by,
        SqlMcpToolSignal.owner_key,
    ):
        _bulk_repoint(session, report, column, old_id, new_id)
    _rename_clashing_workflows(session, old_id, new_id)
    _bulk_repoint(session, report, SqlWorkflow.user_id, old_id, new_id)

    for column, resource_id, resource in (
        (SqlProjectShare.user_id, SqlProjectShare.project_id, SqlProject),
        (SqlScheduledTaskShare.user_id, SqlScheduledTaskShare.scheduled_task_id, SqlScheduledTask),
        (SqlWorkflowShare.user_id, SqlWorkflowShare.workflow_id, SqlWorkflow),
    ):
        _repoint_unique(
            session, report, column, (resource_id.key,), old_id, new_id, _keep_higher_level
        )
        # An owner holds no grant on their own resource, which a merge can produce.
        shares: Any = column.class_
        owned = select(resource.id).where(
            resource.workspace_id == current_workspace_id(), resource.user_id == new_id
        )
        session.execute(
            delete(shares).where(
                shares.workspace_id == current_workspace_id(),
                column == new_id,
                resource_id.in_(owned),
            )
        )

    _repoint_unique(session, report, SqlPreference.user_id, ("key",), old_id, new_id)
    _repoint_unique(session, report, SqlInboxItem.user_id, ("dedupe_key",), old_id, new_id)
    _repoint_unique(
        session,
        report,
        SqlMemory.actor_id,
        ("path",),
        old_id,
        new_id,
        only=(SqlMemory.actor_type == encode_memory_actor_type("user"),),
    )
    _repoint_unique(
        session, report, SqlUserDailyCost.user_id, ("day_utc",), old_id, new_id, _add_daily_cost
    )


def _move_chats(session: Session, report: RemapReport, old_id: str, new_id: str) -> None:
    """Move *old_id*'s chat memberships, messages and read state to *new_id*."""
    from omnigent.stores.chat_store.sqlalchemy_store import dm_key_for

    workspace_id = current_workspace_id()
    members: dict[str, set[str]] = {}
    joined = select(SqlChatMember.channel_id).where(
        SqlChatMember.workspace_id == workspace_id, SqlChatMember.principal_id == old_id
    )
    for channel_id, principal_id in session.execute(
        select(SqlChatMember.channel_id, SqlChatMember.principal_id).where(
            SqlChatMember.workspace_id == workspace_id, SqlChatMember.channel_id.in_(joined)
        )
    ):
        members.setdefault(channel_id, set()).add(principal_id)
    dms = session.scalars(
        select(SqlChatChannel)
        .where(
            SqlChatChannel.workspace_id == workspace_id,
            SqlChatChannel.kind == "dm",
            SqlChatChannel.id.in_(joined),
        )
        .order_by(SqlChatChannel.created_at, SqlChatChannel.id)
    ).all()
    for dm in dms:
        # The key names the people in the DM, so it changes with them. A DM whose key does
        # not match its members, or whose new key is taken, stays readable without one.
        people = members[dm.id]
        moved_key = dm_key_for(people - {old_id} | {new_id})
        if dm.dm_key != dm_key_for(people):
            dm.dm_key = None
            continue
        taken = session.scalar(
            select(SqlChatChannel.id).where(
                SqlChatChannel.workspace_id == workspace_id, SqlChatChannel.dm_key == moved_key
            )
        )
        dm.dm_key = moved_key if taken is None else None
        session.flush()

    _repoint_unique(session, report, SqlChatMember.principal_id, ("channel_id",), old_id, new_id)
    _repoint_unique(
        session,
        report,
        SqlChatRead.principal_id,
        ("channel_id", "thread_root_id"),
        old_id,
        new_id,
    )
    _repoint_unique(session, report, SqlChatUserPref.principal_id, (), old_id, new_id)
    _repoint_unique(
        session,
        report,
        SqlChatMention.target_id,
        ("message_id",),
        old_id,
        new_id,
        only=(SqlChatMention.target_kind == "user",),
    )
    # The client id only recognizes a retried send, and is unique per author.
    _bulk_repoint(session, report, SqlChatMessage.author_id, old_id, new_id, client_id=None)
    for column in (
        SqlChatMessage.deleted_by,
        SqlChatChannel.created_by,
        SqlChatThread.caller_id,
    ):
        _bulk_repoint(session, report, column, old_id, new_id)

    threads = session.scalars(
        select(SqlChatThread).where(
            SqlChatThread.workspace_id == workspace_id,
            SqlChatThread.participants.contains(json.dumps(old_id), autoescape=True),
        )
    ).all()
    for thread in threads:
        people = [new_id if name == old_id else name for name in json.loads(thread.participants)]
        thread.participants = json.dumps(list(dict.fromkeys(people)))
    session.flush()


def remap_identities(
    engine: Engine,
    mapping: dict[str, str],
    *,
    dry_run: bool = True,
    force: bool = False,
    space_store: SpaceStore | None = None,
) -> RemapReport:
    """Rewrite user-identity strings across the database in one transaction.

    For each ``old -> new`` pair (``old == new`` is skipped):

    1. If no ``users`` row exists for ``old``, record it in
       ``skipped_missing`` and move on (nothing references a
       non-existent user — the FK guarantees it). A deleted ``old`` user
       is recorded in ``skipped_deleted`` and keeps its row.
    2. Ensure the ``new`` ``users`` row exists. If ``new`` is absent, a
       row is created carrying ``old``'s ``is_admin`` / ``password_hash``
       / timestamps. If ``new`` already exists as a *distinct* user, the
       pair is **refused** unless ``force`` is set (avoids silently
       merging two people / privilege levels); with ``force`` the rows
       merge and ``is_admin`` becomes ``old OR new``. A deleted ``new``
       user is always refused (``refused_deleted``), and an absent ``new``
       with stored data is refused unless ``force`` is set (``refused_leftovers``).
    3. Repoint every user-id-bearing child column from ``old`` to ``new``
       (grants merge by max level on a collision).
    4. Delete the ``old`` ``users`` row, its Google links and connections, and
       revoke its agent accounts and device sign-ins.

    :param engine: SQLAlchemy engine bound to the target database.
    :param mapping: ``old -> new`` identity map, e.g.
        ``{"alice": "alice@example.com"}``.
    :param dry_run: When ``True`` (default), all changes are rolled back
        and the report reflects what *would* happen. ``False`` commits.
    :param force: Allow merging onto an existing distinct ``new`` user, or onto data
        stored under a ``new`` that has no user row.
    :param space_store: The server's space store, to refuse users who own spaces or
        have a shelf (see the module docstring). ``None`` skips that check.
    :returns: A :class:`RemapReport` describing the outcome.
    """
    from omnigent.server.accounts_store import drop_access_by_name, revoke_device_grants
    from omnigent.stores.chat_store.sqlalchemy_store import revoke_owner_agent_accounts

    report = RemapReport(mapping=dict(mapping))

    with (
        query_name_scope("omnigent.identity_migration.remap_identities"),
        Session(engine) as session,
    ):
        if engine.dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        # Held to the end, so nothing is written under a name while its rows move.
        for user_id in sorted({*mapping, *mapping.values()}):
            lock_account(session, user_id)
        for old_id, new_id in mapping.items():
            if old_id == new_id:
                continue

            old_user = session.get(SqlUser, (current_workspace_id(), old_id))
            if old_user is None:
                report.skipped_missing.append(old_id)
                continue
            if old_user.deleted_at is not None:
                report.skipped_deleted.append(old_id)
                continue

            new_user = session.get(SqlUser, (current_workspace_id(), new_id))
            if new_user is not None and new_user.deleted_at is not None:
                report.refused_deleted.append(f"{old_id} -> {new_id}")
                continue

            if _holds_space_data(old_user, space_store, prune=not dry_run):
                report.refused_spaces.append(f"{old_id} -> {new_id}")
                continue

            if new_user is not None:
                if not force:
                    report.refused.append(f"{old_id} -> {new_id}")
                    continue
            elif not force and _has_leftovers(session, new_id):
                report.refused_leftovers.append(f"{old_id} -> {new_id}")
                continue

            if _lock_host_collisions_and_check_tombstones(session, old_id, new_id):
                report.refused.append(f"{old_id} -> {new_id}")
                continue

            # Google links, agent accounts and sign-ins do not move, and a connection's
            # secret is encrypted for the old name. Those of an id without a row are stale.
            unlinked = [old_id] if new_user is not None else [old_id, new_id]
            for owner_id in unlinked:
                revoked = revoke_owner_agent_accounts(session, owner_id)
                report._bump(SqlChatAgentAccount.__tablename__, revoked)
                revoked = revoke_device_grants(session, owner_id)
                report._bump(SqlDeviceGrant.__tablename__, revoked)
            for model, column in (
                (SqlConnection, SqlConnection.user_id),
                (SqlMcpEventSubscription, SqlMcpEventSubscription.principal_id),
            ):
                dropped = cast(
                    CursorResult[tuple[object]],
                    session.execute(
                        delete(model).where(
                            model.workspace_id == current_workspace_id(), column.in_(unlinked)
                        )
                    ),
                )
                report._bump(model.__tablename__, dropped.rowcount or 0)
            if new_user is None:
                drop_access_by_name(session, new_id)
                _pause_automations(session, report, SqlScheduledTask.user_id == new_id)
                # The new row has no generation, so the moved user can resume them.
                _bulk_repoint(
                    session,
                    report,
                    SqlScheduledTask.user_id,
                    new_id,
                    new_id,
                    account_generation=None,
                )
            links = cast(
                CursorResult[tuple[object]],
                session.execute(
                    delete(SqlGoogleIdentityLink).where(
                        SqlGoogleIdentityLink.workspace_id == current_workspace_id(),
                        SqlGoogleIdentityLink.user_id.in_(unlinked),
                    )
                ),
            )
            report._bump(SqlGoogleIdentityLink.__tablename__, links.rowcount or 0)

            if new_user is not None:
                # Merge: the surviving (new) row gains admin if either had it.
                new_user.is_admin = new_user.is_admin or old_user.is_admin
                report._bump("users")  # merged
            else:
                new_user = SqlUser(
                    id=new_id,
                    is_admin=old_user.is_admin,
                    password_hash=old_user.password_hash,
                    created_at=old_user.created_at,
                    last_login_at=old_user.last_login_at,
                )
                session.add(new_user)
                session.flush()  # new row must exist before children repoint
                report._bump("users")  # created

            # ── session_permissions: per-row so a (new, conv) collision
            # merges to the higher level instead of violating the PK.
            old_grants = (
                session.execute(
                    select(SqlSessionPermission).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.user_id == old_id,
                    )
                )
                .scalars()
                .all()
            )
            for grant in old_grants:
                existing = session.get(
                    SqlSessionPermission, (current_workspace_id(), new_id, grant.conversation_id)
                )
                if existing is not None:
                    if level_rank(grant.level) > level_rank(existing.level):
                        existing.level = grant.level
                    session.delete(grant)
                else:
                    grant.user_id = new_id
                report._bump("session_permissions")
            session.flush()

            old_generation = old_user.account_generation
            new_generation = new_user.account_generation
            _move_automations(
                session,
                report,
                old_id,
                new_id,
                old_generation=old_generation,
                new_generation=new_generation,
            )
            _move_owned_rows(session, report, old_id, new_id)
            _move_chats(session, report, old_id, new_id)

            # account_tokens has two id columns to repoint.
            for column_name in ("user_id", "created_by"):
                column = getattr(SqlAccountToken, column_name)
                result = cast(
                    CursorResult[tuple[object]],
                    session.execute(
                        update(SqlAccountToken)
                        .where(
                            SqlAccountToken.workspace_id == current_workspace_id(),
                            column == old_id,
                        )
                        .values(**{column_name: new_id})
                    ),
                )
                report._bump(SqlAccountToken.__tablename__, result.rowcount or 0)

            # ── hosts.user_id is a unique-constraint part (user_id, name); a
            # collision with an existing (new, name) host would violate the
            # constraint, so guard per-row. Rare in OSS (hosts are a
            # Databricks-connect feature), but correctness over assumption.
            old_hosts = (
                session.execute(
                    select(SqlHost).where(
                        SqlHost.workspace_id == current_workspace_id(),
                        SqlHost.user_id == old_id,
                    )
                )
                .scalars()
                .all()
            )
            for host in old_hosts:
                # Check if the new owner already has a host with the same name
                # (collision on the uq_hosts_workspace_user_id_name unique constraint).
                # PK is now (workspace_id, host_id) so we SELECT by the unique key.
                clash = session.execute(
                    select(SqlHost).where(
                        SqlHost.workspace_id == current_workspace_id(),
                        SqlHost.user_id == new_id,
                        SqlHost.name == host.name,
                    )
                ).scalar_one_or_none()
                if clash is not None:
                    session.delete(host)  # new owner already has this host name
                else:
                    host.user_id = new_id
                    if host.account_generation == old_generation:
                        host.account_generation = new_generation
                report._bump("hosts")
            session.flush()

            # ── Finally remove the old principal. Children are already
            # repointed, so the ON DELETE CASCADE on session_permissions
            # has nothing left to take down.
            session.delete(old_user)
            report._bump("users_deleted")
            session.flush()

        if dry_run:
            session.rollback()
            report.committed = False
        else:
            session.commit()
            report.committed = True

    return report
