"""Tests for the accounts → OIDC identity remap.

Covers :func:`omnigent.server.identity_migration.remap_identities` and
``build_domain_mapping`` against a real SQLite database, plus the
``omnigent debug migrate-accounts-to-oidc`` CLI wrapper via Click's
``CliRunner``.

The load-bearing properties: every user-id-bearing column is repointed,
``is_admin`` survives the move, dry runs mutate nothing, grant
collisions merge to the higher level, and an existing distinct NEW id
is refused without ``--force``.
"""

from __future__ import annotations

import json
import shutil
import uuid
from typing import Any

import pytest
from click.testing import CliRunner
from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.cli import cli
from omnigent.db.db_models import (
    SqlAccountToken,
    SqlAgent,
    SqlChatMention,
    SqlChatMessage,
    SqlChatRead,
    SqlChatThread,
    SqlComment,
    SqlConnection,
    SqlDeviceGrant,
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
    SqlScheduledTask,
    SqlScheduledTaskRun,
    SqlScheduledTaskShare,
    SqlSessionPermission,
    SqlUser,
    SqlUserDailyCost,
    SqlWorkflow,
    SqlWorkflowShare,
)
from omnigent.db.enum_codecs import (
    decode_scheduled_task_run_status,
    decode_scheduled_task_state,
    encode_account_token_kind,
    encode_agent_kind,
    encode_comment_status,
    encode_device_grant_status,
    encode_host_status,
    encode_memory_actor_type,
    encode_policy_scope,
    encode_policy_type,
    encode_scheduled_task_run_status,
    encode_scheduled_task_run_trigger_kind,
    encode_scheduled_task_state,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.identity_migration import build_domain_mapping, remap_identities
from omnigent.server.passwords import hash_password
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.spaces.grant_store import SpaceGrantStore


def _conversation(db_uri: str) -> str:
    """Create a conversation and return its id (FK target for grants)."""
    return SqlAlchemyConversationStore(db_uri).create_conversation().id


# ── build_domain_mapping ──────────────────────────────────────────


def test_build_domain_mapping_skips_emails_and_reserved(db_uri: str) -> None:
    """Bare usernames map to ``user@domain``; emails / reserved are skipped.

    A user already keyed by email needs no remap, and the ``local`` /
    ``__public__`` sentinels must never be rewritten.
    """
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("bob", hash_password("password123"))
    account_store.create_user_with_password("carol@already.com", hash_password("password123"))
    # The "local" sentinel row is created by migrations; ensure it exists.
    SqlAlchemyPermissionStore(db_uri).ensure_user("local", is_admin=True)

    engine = get_or_create_engine(db_uri)
    mapping = build_domain_mapping(engine, "example.com")

    assert mapping == {"alice": "alice@example.com", "bob": "bob@example.com"}


def test_build_domain_mapping_strips_leading_at(db_uri: str) -> None:
    """A ``--domain @example.com`` value is tolerated (leading @ stripped)."""
    SqlAlchemyAccountStore(db_uri).create_user_with_password("alice", hash_password("password123"))
    mapping = build_domain_mapping(get_or_create_engine(db_uri), "@example.com")
    assert mapping == {"alice": "alice@example.com"}


# ── remap_identities: the core move ───────────────────────────────


def test_remap_moves_user_grant_and_admin(db_uri: str) -> None:
    """A committed remap moves the user row + grant and preserves is_admin."""
    account_store = SqlAlchemyAccountStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"), is_admin=True)
    conv_id = _conversation(db_uri)
    perm_store.grant("alice", conv_id, level=3)

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
    )

    assert report.committed is True
    # Old principal is gone; new one exists and kept admin.
    assert account_store.get_user("alice") is None
    new_user = account_store.get_user("alice@example.com")
    assert new_user is not None
    assert new_user.is_admin is True
    # The grant moved to the new id at the same level.
    moved = perm_store.get("alice@example.com", conv_id)
    assert moved is not None and moved.level == 3
    assert perm_store.get("alice", conv_id) is None


def test_domain_move_reports_deleted_users(db_uri: str) -> None:
    """``--domain`` leaves a deleted user's row as it is and says so."""
    accounts = SqlAlchemyAccountStore(db_uri)
    for name in ("alice", "former"):
        accounts.create_user_with_password(name, hash_password("password123"))
    assert accounts.delete_user("former") is True

    command = ["debug", "migrate-accounts-to-oidc", db_uri, "--domain", "example.com"]
    result = CliRunner().invoke(cli, [*command, "--no-spaces", "--commit"])

    assert result.exit_code == 0, result.output
    assert "skipped (deleted user): former" in result.output
    assert accounts.get_user("alice@example.com") is not None
    with Session(get_or_create_engine(db_uri)) as session:
        assert session.get(SqlUser, (0, "former@example.com")) is None
        former = session.get(SqlUser, (0, "former"))
        assert former is not None and former.deleted_at is not None


@pytest.mark.parametrize("force", [False, True])
def test_remap_refuses_a_deleted_target(db_uri: str, force: bool) -> None:
    """A live user is not merged into a deleted one, also with ``force``."""
    accounts = SqlAlchemyAccountStore(db_uri)
    for name in ("sam", "sam@example.com"):
        accounts.create_user_with_password(name, hash_password("password123"))
    assert accounts.delete_user("sam@example.com") is True

    report = remap_identities(
        get_or_create_engine(db_uri), {"sam": "sam@example.com"}, dry_run=False, force=force
    )

    assert report.refused_deleted == ["sam -> sam@example.com"]
    assert report.refused == []
    assert accounts.get_user("sam") is not None
    assert accounts.get_user("sam@example.com") is None


def test_remap_revokes_agent_accounts(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Agent accounts end with the move, for the old name and for a name without a user row."""
    from omnigent.stores.chat_store.sqlalchemy_store import SqlAlchemyChatStore

    monkeypatch.setenv("OMNIGENT_CHAT_AGENT_SECRET", "test-chat-agent-secret")
    accounts = SqlAlchemyAccountStore(db_uri)
    chat = SqlAlchemyChatStore(db_uri)
    engine = get_or_create_engine(db_uri)
    for name in ("jens", "robert", "carol"):
        accounts.create_user_with_password(name, hash_password("password123"))
        chat.create_agent_account(name, "Helper", f"{name}-helper")
    with Session(engine) as session:
        session.delete(session.get(SqlUser, (0, "robert")))
        session.commit()

    report = remap_identities(engine, {"jens": "robert"}, dry_run=False)

    assert report.per_table["chat_agent_accounts"] == 2
    assert [account.owner_id for account in chat.list_active_agent_accounts()] == ["carol"]


def test_remap_removes_google_links(db_uri: str) -> None:
    """A Google link follows neither the moved user nor the next holder of the name."""
    accounts = SqlAlchemyAccountStore(db_uri)
    engine = get_or_create_engine(db_uri)
    for name in ("jens", "bob", "robert"):
        accounts.create_user_with_password(name, hash_password("password123"))
    assert accounts.link_google("issuer", "sub-jens", "jens", "jens@example.com") == "ok"
    assert accounts.link_google("issuer", "sub-stale", "robert", "robert@example.com") == "ok"
    # A link without a user row, as an earlier move leaves it.
    with Session(engine) as session:
        session.delete(session.get(SqlUser, (0, "robert")))
        session.commit()

    remap_identities(
        engine,
        {"jens": "robert", "bob": "jens"},
        dry_run=False,
    )

    assert accounts.get_user("jens") is not None
    assert accounts.google_user_for_subject("issuer", "sub-jens") is None
    assert accounts.google_user_for_subject("issuer", "sub-stale") is None


def _new_id() -> str:
    return uuid.uuid4().hex


def _automation(user_id: str, generation: str | None, name: str = "build") -> SqlScheduledTask:
    return SqlScheduledTask(
        id=_new_id(),
        name=name,
        prompt="p",
        rrule="FREQ=DAILY",
        agent_id=_new_id(),
        user_id=user_id,
        account_generation=generation,
        next_run_at=1,
        created_at=1,
    )


def _owned_rows(user_id: str, *, name: str) -> list[Any]:
    """One row of each kind that names its owner only by username."""
    project_id = _new_id()
    return [
        SqlProject(id=project_id, name=name, user_id=user_id, created_at=1),
        SqlProjectTicket(
            project_id=project_id,
            id=_new_id(),
            title="t",
            description="d",
            stage_id="todo",
            labels=[],
            latest_update="",
            comment_count=0,
            next_event_position=1,
            owner_id=user_id,
            requested_by=user_id,
            created_at=1,
            updated_at=1,
        ),
        SqlAgent(
            id=_new_id(),
            created_at=1,
            name=name,
            bundle_location="b",
            kind=encode_agent_kind("user"),
            created_by=user_id,
        ),
        _automation(user_id, None, name),
        SqlWorkflow(
            id=_new_id(),
            user_id=user_id,
            name=name,
            description=b"d",
            plan=b"p",
            created_at=1,
            updated_at=1,
        ),
        SqlPreference(user_id=user_id, key="theme", value=json.dumps(user_id)),
        SqlMemory(
            actor_type=encode_memory_actor_type("user"),
            actor_id=user_id,
            path="notes.md",
            content=user_id,
            created_at=1,
            updated_at=1,
        ),
        SqlInboxItem(
            id=_new_id(),
            user_id=user_id,
            source_session_id=_new_id(),
            agent_id=_new_id(),
            dedupe_key=name,
            status=1,
            content={"title": "t"},
            created_at=1,
        ),
        SqlUserDailyCost(user_id=user_id, day_utc="2026-01-01", cost_usd=2.0, updated_at=1),
        SqlMcpToolSignal(
            id=_new_id(),
            created_at=1,
            kind="feedback",
            source="mcp_http",
            tool="general",
            principal_kind="user",
            owner_key=user_id,
            fingerprint="f",
        ),
    ]


def _shares(user_id: str, level: int, project_id: str, task_id: str, flow_id: str) -> list[Any]:
    """The three kinds of grant *user_id* can hold on another user's resource."""
    return [
        SqlProjectShare(project_id=project_id, user_id=user_id, level=level, created_at=1),
        SqlScheduledTaskShare(scheduled_task_id=task_id, user_id=user_id, level=level),
        SqlWorkflowShare(workflow_id=flow_id, user_id=user_id, level=level),
    ]


# Every column the move rewrites besides the chat tables.
_OWNER_COLUMNS = (
    SqlProject.user_id,
    SqlProjectTicket.owner_id,
    SqlProjectTicket.requested_by,
    SqlAgent.created_by,
    SqlScheduledTask.user_id,
    SqlWorkflow.user_id,
    SqlPreference.user_id,
    SqlMemory.actor_id,
    SqlInboxItem.user_id,
    SqlUserDailyCost.user_id,
    SqlMcpToolSignal.owner_key,
)
_GRANT_COLUMNS = (SqlProjectShare.user_id, SqlScheduledTaskShare.user_id, SqlWorkflowShare.user_id)


def test_remap_moves_what_a_user_owns(db_uri: str) -> None:
    """Owned rows and grants follow the user."""
    SqlAlchemyAccountStore(db_uri).create_user_with_password("jens", hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.add_all(_owned_rows("jens", name="build"))
        session.add_all(_shares("jens", 1, _new_id(), _new_id(), _new_id()))
        session.commit()

    report = remap_identities(engine, {"jens": "jens@example.com"}, dry_run=False)

    with Session(engine) as session:
        for column in (*_OWNER_COLUMNS, *_GRANT_COLUMNS):
            assert session.scalars(select(column)).all() == ["jens@example.com"], column
    assert report.per_table["projects"] == 1


@pytest.mark.parametrize("merge", [False, True])
def test_remap_keeps_only_the_users_own_automations_running(db_uri: str, merge: bool) -> None:
    """Automations and hosts keep their account; an earlier holder's automation ends."""
    accounts = SqlAlchemyAccountStore(db_uri)
    engine = get_or_create_engine(db_uri)
    jens = accounts.create_user_with_password("jens", hash_password("password123"))
    if merge:
        accounts.create_user_with_password("robert", hash_password("password123"))
    with Session(engine) as session:
        session.add_all(
            [
                _automation("jens", jens.account_generation, "own"),
                _automation("jens", "former", "earlier"),
                _automation("jens", None, "unbound"),
                SqlHost(
                    host_id=_new_id(),
                    user_id="jens",
                    name="laptop",
                    account_generation=jens.account_generation,
                    status=encode_host_status("online"),
                    created_at=1,
                    updated_at=1,
                ),
            ]
        )
        session.commit()

    remap_identities(engine, {"jens": "robert"}, dry_run=False, force=merge)

    with Session(engine) as session:
        user = session.get(SqlUser, (0, "robert"))
        assert user is not None
        tasks = {task.name: task for task in session.scalars(select(SqlScheduledTask))}
        states = {name: decode_scheduled_task_state(task.state) for name, task in tasks.items()}
        assert states == {"own": "active", "earlier": "deleted", "unbound": "paused"}
        assert tasks["earlier"].next_run_at is None and tasks["unbound"].next_run_at is None
        assert tasks["own"].account_generation == user.account_generation
        host = session.scalars(select(SqlHost)).one()
        assert (host.user_id, host.account_generation) == ("robert", user.account_generation)


def _waiting_run(task: SqlScheduledTask) -> SqlScheduledTaskRun:
    """A "Run now" request that has not started."""
    return SqlScheduledTaskRun(
        id=_new_id(),
        scheduled_task_id=task.id,
        status=encode_scheduled_task_run_status("scheduled"),
        trigger_kind=encode_scheduled_task_run_trigger_kind("manual"),
        scheduled_at=1,
    )


def test_remap_skips_waiting_runs_of_unbound_automations(db_uri: str) -> None:
    """A waiting request starts only for an automation of the moved account."""
    jens = SqlAlchemyAccountStore(db_uri).create_user_with_password(
        "jens", hash_password("password123")
    )
    engine = get_or_create_engine(db_uri)
    own = _automation("jens", jens.account_generation, "own")
    unbound = _automation("jens", None, "unbound")
    stopped = _automation("jens", None, "stopped")
    stopped.state = encode_scheduled_task_state("paused")
    tasks = {task.id: task.name for task in (own, unbound, stopped)}
    with Session(engine) as session:
        session.add_all([_waiting_run(task) for task in (own, unbound, stopped)])
        session.add_all([own, unbound, stopped])
        session.commit()

    report = remap_identities(engine, {"jens": "jens@example.com"}, dry_run=False)

    with Session(engine) as session:
        states = {
            tasks[run.scheduled_task_id]: decode_scheduled_task_run_status(run.status)
            for run in session.scalars(select(SqlScheduledTaskRun))
        }
    assert states == {"own": "scheduled", "unbound": "skipped", "stopped": "skipped"}
    assert (report.automations_paused, report.automations_ended) == (1, 0)


@pytest.mark.parametrize("kind", range(15))
def test_remap_refuses_a_name_with_data_but_no_user(db_uri: str, kind: int) -> None:
    """Each kind of data stored under a new name without a user row stops the move."""
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("jens", hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    leftovers = _owned_rows("robert", name="old")
    leftovers += _shares("robert", 1, _new_id(), _new_id(), _new_id())[1:]
    leftovers.append(
        SqlHost(
            host_id=_new_id(),
            user_id="robert",
            name="laptop",
            status=encode_host_status("online"),
            created_at=1,
            updated_at=1,
        )
    )
    leftovers.append(SqlSessionPermission(user_id="robert", conversation_id=_new_id(), level=4))
    leftovers.append(
        SqlComment(
            id=_new_id(),
            conversation_id=_new_id(),
            path="a.py",
            start_index=0,
            end_index=1,
            body="b",
            status=encode_comment_status("draft"),
            created_at=1,
            updated_at=1,
            created_by="robert",
        )
    )
    assert len(leftovers) == 15
    with Session(engine) as session:
        session.add(leftovers[kind])
        session.commit()

    report = remap_identities(engine, {"jens": "robert"}, dry_run=False)

    assert report.refused_leftovers == ["jens -> robert"]
    assert report.per_table == {}
    assert accounts.get_user("jens") is not None and accounts.get_user("robert") is None


def test_remap_with_force_takes_leftovers_but_stops_their_automations(db_uri: str) -> None:
    """With force the moved user gets the data, and nothing in it starts by itself."""
    SqlAlchemyAccountStore(db_uri).create_user_with_password("jens", hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    leftover = _automation("robert", "former", "old")
    with Session(engine) as session:
        session.add(_waiting_run(leftover))
        session.add(leftover)
        session.add(SqlProject(id=_new_id(), name="old", user_id="robert", created_at=1))
        session.commit()

    report = remap_identities(engine, {"jens": "robert"}, dry_run=False, force=True)

    assert report.refused_leftovers == [] and report.automations_paused == 1
    with Session(engine) as session:
        assert session.get(SqlUser, (0, "robert")) is not None
        assert session.scalars(select(SqlProject.user_id)).all() == ["robert"]
        task = session.scalars(select(SqlScheduledTask)).one()
        assert decode_scheduled_task_state(task.state) == "paused"
        user = session.get(SqlUser, (0, "robert"))
        # The same registration, so the moved user can resume it.
        assert user is not None and task.account_generation == user.account_generation
        run = session.scalars(select(SqlScheduledTaskRun)).one()
        assert decode_scheduled_task_run_status(run.status) == "skipped"


def test_cli_names_leftovers_and_asks_to_stop_the_server(db_uri: str) -> None:
    """The operator sees which name to check, and that the server must not run."""
    SqlAlchemyAccountStore(db_uri).create_user_with_password("jens", hash_password("password123"))
    with Session(get_or_create_engine(db_uri)) as session:
        session.add(SqlProject(id=_new_id(), name="old", user_id="robert", created_at=1))
        session.commit()
    command = ["debug", "migrate-accounts-to-oidc"]

    refused = CliRunner().invoke(cli, [*command, db_uri, "--map", "jens=robert", "--no-spaces"])
    shown = CliRunner().invoke(cli, [*command, "--help"])

    assert refused.exit_code == 0, refused.output
    assert "data is stored under it" in refused.output and "jens -> robert" in refused.output
    assert "Stop the server before you apply it" in " ".join(shown.output.split())


def test_remap_locks_every_account_first(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both sides of every pair are locked in one order before anything moves."""
    from omnigent.server import identity_migration

    accounts = SqlAlchemyAccountStore(db_uri)
    for name in ("jens", "bob"):
        accounts.create_user_with_password(name, hash_password("password123"))
    lock, locked = identity_migration.lock_account, []

    def record(session: Session, user_id: str) -> SqlUser | None:
        assert set(session.scalars(select(SqlUser.id))) >= {"jens", "bob"}
        locked.append(user_id)
        return lock(session, user_id)

    monkeypatch.setattr(identity_migration, "lock_account", record)
    remap_identities(
        get_or_create_engine(db_uri), {"jens": "robert", "bob": "carol"}, dry_run=False
    )

    assert locked == ["bob", "carol", "jens", "robert"]


def test_remap_merge_combines_owned_rows(db_uri: str) -> None:
    """A merge keeps the target's entry, adds up cost, and loses no workflow."""
    accounts = SqlAlchemyAccountStore(db_uri)
    engine = get_or_create_engine(db_uri)
    shared = (_new_id(), _new_id(), _new_id())
    for name in ("jens", "robert"):
        accounts.create_user_with_password(name, hash_password("password123"))
    with Session(engine) as session:
        old_rows = _owned_rows("jens", name="build")
        session.add_all([*old_rows, *_owned_rows("robert", name="build")])
        session.add_all([*_shares("jens", 3, *shared), *_shares("robert", 1, *shared)])
        # robert holds a grant on what becomes robert's own project.
        project = next(row for row in old_rows if isinstance(row, SqlProject))
        session.add(
            SqlProjectShare(project_id=project.id, user_id="robert", level=1, created_at=1)
        )
        session.commit()

    remap_identities(engine, {"jens": "robert"}, dry_run=False, force=True)

    with Session(engine) as session:
        for column in (*_OWNER_COLUMNS, *_GRANT_COLUMNS):
            assert set(session.scalars(select(column))) == {"robert"}, column
        for column in (SqlProjectShare, SqlScheduledTaskShare, SqlWorkflowShare):
            assert session.scalars(select(column.level)).all() == [3], column
        assert set(session.scalars(select(SqlWorkflow.name))) == {"build", "build-2"}
        assert session.scalars(select(SqlPreference.value)).all() == ['"robert"']
        assert session.scalars(select(SqlMemory.content)).all() == ["robert"]
        assert session.scalars(select(SqlUserDailyCost.cost_usd)).all() == [4.0]


def test_remap_removes_connections_and_device_sign_ins(db_uri: str) -> None:
    """Stored credentials end with the move, also those of a name without a user row."""
    SqlAlchemyAccountStore(db_uri).create_user_with_password("jens", hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        for name in ("jens", "robert", "carol"):
            session.add(
                SqlConnection(
                    user_id=name,
                    provider="github",
                    secret_enc="s",
                    metadata_json="{}",
                    created_at=1,
                    updated_at=1,
                )
            )
            session.add(
                SqlDeviceGrant(
                    id=name,
                    device_code_hash=name,
                    user_code=name,
                    user_id=name,
                    refresh_token_hash=name,
                    status=encode_device_grant_status("approved"),
                    created_at=1,
                    expires_at=2,
                )
            )
            session.add(
                SqlMcpEventSubscription(
                    id=_new_id(),
                    principal_id=name,
                    event_name="e",
                    url="https://hook.example.com",
                    secret="s",
                    refresh_before=1,
                    created_at=1,
                )
            )
        session.commit()

    remap_identities(engine, {"jens": "robert"}, dry_run=False)

    with Session(engine) as session:
        assert session.scalars(select(SqlConnection.user_id)).all() == ["carol"]
        assert session.scalars(select(SqlMcpEventSubscription.principal_id)).all() == ["carol"]
        active = select(SqlDeviceGrant.id).where(SqlDeviceGrant.refresh_token_hash.is_not(None))
        assert session.scalars(active).all() == ["carol"]


def test_remap_moves_chats(db_uri: str) -> None:
    """Both people of a DM keep it, and the freed names open a new one."""
    from omnigent.stores.chat_store.sqlalchemy_store import SqlAlchemyChatStore

    accounts = SqlAlchemyAccountStore(db_uri)
    chat = SqlAlchemyChatStore(db_uri)
    engine = get_or_create_engine(db_uri)
    for name in ("jens", "robert"):
        accounts.create_user_with_password(name, hash_password("password123"))
    dm = chat.get_or_create_dm(["jens", "robert"]).channel
    # A chat left under the target name, which has no user row.
    stale = chat.get_or_create_dm(["jens@example.com", "carol"]).channel
    assert dm is not None and stale is not None
    root = chat.post_message(dm.id, "jens", "hello <@robert>", client_id="c1").message
    assert root is not None
    chat.post_message(dm.id, "robert", "hi", thread_root_id=root.id)
    chat.mark_read(dm.id, "jens", root.id)

    remap_identities(
        engine, {"jens": "jens@example.com", "robert": "robert@example.com"}, dry_run=False
    )

    people = ["jens@example.com", "robert@example.com"]
    reopened = chat.get_or_create_dm(people).channel
    assert reopened is not None and reopened.id == dm.id
    assert [c.id for c in chat.list_joined_dms("jens@example.com")] == [dm.id]
    assert sorted(m.principal_id for m in chat.list_members(dm.id)) == people
    with Session(engine) as session:
        assert set(session.scalars(select(SqlChatMessage.author_id))) == set(people)
        assert session.scalars(select(SqlChatRead.principal_id)).all() == ["jens@example.com"]
        assert set(session.scalars(select(SqlChatMention.target_id))) <= set(people)
        thread = session.scalars(select(SqlChatThread)).one()
        assert set(json.loads(thread.participants)) <= set(people)
    fresh = chat.get_or_create_dm(["jens", "robert"]).channel
    assert fresh is not None and fresh.id != dm.id


def test_remap_merge_keeps_both_dms_readable(db_uri: str) -> None:
    """Two DMs with the same person stay, and only one of them is reopened by name."""
    from omnigent.stores.chat_store.sqlalchemy_store import SqlAlchemyChatStore

    accounts = SqlAlchemyAccountStore(db_uri)
    chat = SqlAlchemyChatStore(db_uri)
    for name in ("jens", "robert", "carol"):
        accounts.create_user_with_password(name, hash_password("password123"))
    old = chat.get_or_create_dm(["jens", "carol"]).channel
    kept = chat.get_or_create_dm(["robert", "carol"]).channel
    group = chat.get_or_create_dm(["jens", "robert", "carol"]).channel
    assert old is not None and kept is not None and group is not None

    remap_identities(get_or_create_engine(db_uri), {"jens": "robert"}, dry_run=False, force=True)

    assert {c.id for c in chat.list_joined_dms("robert")} == {old.id, kept.id, group.id}
    assert chat.list_joined_dms("jens") == ()
    reopened = chat.get_or_create_dm(["robert", "carol"]).channel
    assert reopened is not None and reopened.id == kept.id


def _space_service(db_uri: str, store, user: str):  # type: ignore[no-untyped-def]
    """*user*'s space service, with the viewer the space routes would resolve."""
    from omnigent.spaces.access import PermissionStoreSpaceAccess
    from omnigent.spaces.service import SpaceService, SpaceViewer

    permissions = SpaceGrantStore(db_uri)
    registration = permissions.account_registrations([user]).get(user)
    access = PermissionStoreSpaceAccess(store, permissions)
    return SpaceService(store, access, SpaceViewer(user, registration))


def test_remap_refuses_a_user_with_spaces_and_leaves_them_reachable(db_uri: str, tmp_path) -> None:
    """Spaces live outside these tables, so a user holding them is refused, not stranded."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    permissions = SpaceGrantStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    accounts.create_user_with_password("bob", hash_password("password123"))
    accounts.create_user_with_password("carol", hash_password("password123"))
    board = _space_service(db_uri, store, "alice").create("Synthetic board")
    _space_service(db_uri, store, "alice").pin(board["id"], {"pinned": True})
    permissions.grant_for_space("bob", board["id"], 2)

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com", "carol": "carol@example.com"},
        dry_run=False,
        space_store=store,
    )

    assert report.refused_spaces == ["alice -> alice@example.com"]
    # Carol has no space data, so her remap goes ahead in the same run.
    assert account_store_ids(db_uri) >= {"alice", "carol@example.com"}
    assert accounts.get_user("carol") is None
    # Alice keeps her space, her pin and her collaborator.
    alice = _space_service(db_uri, store, "alice")
    assert [item["id"] for item in alice.list_owned()["items"]] == [board["id"]]
    assert [item["id"] for item in alice.shelf()["pinned"]] == [board["id"]]
    assert [item["id"] for item in _space_service(db_uri, store, "bob").shared()["items"]] == [
        board["id"]
    ]


def test_remap_refuses_a_user_whose_only_shelf_entry_is_a_hidden_space(
    db_uri: str, tmp_path
) -> None:
    """A space someone shares, shown beside a session and then hidden, is still the user's
    shelf history: the user is refused, not stranded."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    permissions = SpaceGrantStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    accounts.create_user_with_password("bob", hash_password("password123"))
    board = _space_service(db_uri, store, "bob").create("Synthetic board")
    permissions.grant_for_space("alice", board["id"], 1)
    alice = _space_service(db_uri, store, "alice")
    alice.link_session(board["id"], "a" * 32, {"linked": True})
    alice.link_session(board["id"], "a" * 32, {"linked": False})

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        space_store=store,
    )

    assert report.refused_spaces == ["alice -> alice@example.com"]


@pytest.mark.parametrize("left", ["pinned", "shown_beside_a_session"])
def test_remap_goes_ahead_once_a_user_deleted_a_space_still_on_their_shelf(
    db_uri: str, tmp_path, left: str
) -> None:
    """Deleting the space is enough: the shelf keeping its ID strands nothing."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    alice = _space_service(db_uri, store, "alice")
    board = alice.create("Synthetic board")
    if left == "pinned":
        alice.pin(board["id"], {"pinned": True})
    else:
        alice.link_session(board["id"], "a" * 32, {"linked": True})
    alice.delete(board["id"])

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        space_store=store,
    )

    assert report.refused_spaces == []


def test_remap_goes_ahead_once_a_user_deleted_their_spaces_and_cleared_the_shelf(
    db_uri: str, tmp_path
) -> None:
    """Following the refusal's advice works: unpinned, hidden and deleted, nothing of the
    user's is left to strand, even though the shelf keeps its emptied documents."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    alice = _space_service(db_uri, store, "alice")
    board = alice.create("Synthetic board")
    alice.pin(board["id"], {"pinned": True})

    def remap() -> list[str]:
        report = remap_identities(
            get_or_create_engine(db_uri),
            {"alice": "alice@example.com"},
            dry_run=False,
            space_store=store,
        )
        return report.refused_spaces

    assert remap() == ["alice -> alice@example.com"]
    alice.pin(board["id"], {"pinned": False})
    alice.delete(board["id"])

    assert remap() == []
    assert accounts.get_user("alice@example.com") is not None


@pytest.mark.parametrize("sessions", [49, 50, 51, 201, 260])
def test_remap_goes_ahead_after_spaces_were_shown_and_hidden_beside_many_sessions(
    db_uri: str, tmp_path, sessions: int
) -> None:
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    alice = _space_service(db_uri, store, "alice")
    board = alice.create("Synthetic board")
    for n in range(sessions):
        session_id = f"s{n:03d}" + "0" * 28
        alice.link_session(board["id"], session_id, {"linked": True})
        alice.link_session(board["id"], session_id, {"linked": False})
    alice.delete(board["id"])

    def remap(dry_run: bool) -> list[str]:
        report = remap_identities(
            get_or_create_engine(db_uri),
            {"alice": "alice@example.com"},
            dry_run=dry_run,
            space_store=store,
        )
        return report.refused_spaces

    def session_documents() -> int:
        total, cursor = 0, None
        while True:
            page = alice._shelf.list("sessions", limit=50, cursor=cursor)
            total += len(page.items)
            cursor = page.next_cursor
            if cursor is None:
                return total

    # A dry run predicts the real run, and writes nothing: the documents are still there after it.
    assert session_documents() == sessions
    assert remap(dry_run=True) == []
    assert session_documents() == sessions
    assert remap(dry_run=False) == []
    assert session_documents() == 0
    assert accounts.get_user("alice@example.com") is not None


def account_store_ids(db_uri: str) -> set[str]:
    """Every user ID in the default workspace."""
    with Session(get_or_create_engine(db_uri)) as session:
        return set(session.execute(select(SqlUser.id)).scalars())


def test_remap_repoints_comments_policies_tokens_hosts(db_uri: str) -> None:
    """Every user-id-bearing column is repointed, not just users/grants."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    engine = get_or_create_engine(db_uri)

    # Seed one row per referencing table keyed on "alice".
    with Session(engine) as s:
        s.add(
            SqlComment(
                id="747618b4b2dd94383e50ddf180ceddc3",
                conversation_id="8af356d908005a65f872c246158c6293",
                path="a.py",
                start_index=0,
                end_index=1,
                body="hi",
                status=encode_comment_status("draft"),
                created_at=1,
                # created_at scaled to epoch-µs, matching the store's invariant.
                updated_at=1_000_000,
                created_by="alice",
            )
        )
        s.add(
            SqlPolicy(
                id="12a6858438cb1aa1b9e00dc79bb04dd9",
                name="p",
                session_id=None,
                scope=encode_policy_scope("default"),
                created_at=1,
                type=encode_policy_type("python"),
                handler="x.y",
                created_by="alice",
            )
        )
        s.add(
            SqlAccountToken(
                id="tok_1",
                kind=encode_account_token_kind("invite"),
                user_id=None,
                created_by="alice",
                created_at=1,
                expires_at=10_000_000_000,
            )
        )
        s.add(
            SqlHost(
                user_id="alice",
                name="laptop",
                host_id="a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1",
                status=encode_host_status("offline"),
                created_at=1,
                updated_at=1,
            )
        )
        s.commit()

    remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False)

    with Session(engine) as s:
        assert (
            s.get(
                SqlComment,
                (0, "8af356d908005a65f872c246158c6293", "747618b4b2dd94383e50ddf180ceddc3"),
            ).created_by
            == "alice@example.com"
        )
        assert (
            s.get(SqlPolicy, (0, "12a6858438cb1aa1b9e00dc79bb04dd9")).created_by
            == "alice@example.com"
        )
        assert s.get(SqlAccountToken, (0, "tok_1")).created_by == "alice@example.com"
        host_owners = s.execute(select(SqlHost.user_id)).scalars().all()
        assert host_owners == ["alice@example.com"]


def test_remap_refuses_host_name_collision_with_tombstone(db_uri: str) -> None:
    account_store = SqlAlchemyAccountStore(db_uri)
    for user_id in (
        "alice",
        "alice@example.com",
        "bob",
        "bob@example.com",
    ):
        account_store.create_user_with_password(user_id, hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    hosts = [
        SqlHost(
            user_id="alice",
            name="old-tombstone",
            host_id="07d47e6d61e34c79a4fab73c1a1b8790",
            status=encode_host_status("offline"),
            created_at=1,
            updated_at=1,
            sandbox_provider="modal",
            sandbox_id="old-tombstone-sandbox",
            deleted_at=1,
        ),
        SqlHost(
            user_id="alice@example.com",
            name="old-tombstone",
            host_id="5a719585ea684939a0dc82fd321b8348",
            status=encode_host_status("online"),
            created_at=1,
            updated_at=1,
            sandbox_provider="modal",
            sandbox_id="new-live-sandbox",
        ),
        SqlHost(
            user_id="bob",
            name="new-tombstone",
            host_id="dfe6c207feec41cbaf6b91fafbf7a334",
            status=encode_host_status("online"),
            created_at=1,
            updated_at=1,
            sandbox_provider="modal",
            sandbox_id="old-live-sandbox",
        ),
        SqlHost(
            user_id="bob@example.com",
            name="new-tombstone",
            host_id="a017ff8f65044b01a68be30a7b4f75cc",
            status=encode_host_status("offline"),
            created_at=1,
            updated_at=1,
            sandbox_provider="modal",
            sandbox_id="new-tombstone-sandbox",
            deleted_at=1,
        ),
    ]
    expected_hosts = {
        host.host_id: (host.user_id, host.sandbox_id, host.deleted_at) for host in hosts
    }
    with Session(engine) as session:
        session.add_all(hosts)
        session.commit()

    report = remap_identities(
        engine,
        {
            "alice": "alice@example.com",
            "bob": "bob@example.com",
        },
        dry_run=False,
        force=True,
    )

    assert report.refused == [
        "alice -> alice@example.com",
        "bob -> bob@example.com",
    ]
    for user_id in ("alice", "alice@example.com", "bob", "bob@example.com"):
        assert account_store.get_user(user_id) is not None
    with Session(engine) as session:
        persisted = {
            host.host_id: (host.user_id, host.sandbox_id, host.deleted_at)
            for host in session.execute(select(SqlHost)).scalars()
        }
    assert persisted == expected_hosts


def test_dry_run_mutates_nothing_but_reports(db_uri: str) -> None:
    """A dry run reports would-change counts but leaves the DB untouched."""
    account_store = SqlAlchemyAccountStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"), is_admin=True)
    conv_id = _conversation(db_uri)
    perm_store.grant("alice", conv_id, level=3)

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=True,
    )

    assert report.committed is False
    # Report still reflects what *would* change.
    assert report.per_table.get("session_permissions") == 1
    assert report.per_table.get("users") == 1
    # But nothing actually moved.
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None
    assert perm_store.get("alice", conv_id) is not None


def test_grant_collision_merges_to_higher_level(db_uri: str) -> None:
    """When NEW already has a grant on the same conversation, levels merge to max."""
    account_store = SqlAlchemyAccountStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("alice@example.com", hash_password("password123"))
    conv_id = _conversation(db_uri)
    perm_store.grant("alice", conv_id, level=3)  # old has manage
    perm_store.grant("alice@example.com", conv_id, level=1)  # new has read

    # NEW exists distinctly → needs force to merge.
    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        force=True,
    )

    assert report.committed is True
    merged = perm_store.get("alice@example.com", conv_id)
    assert merged is not None and merged.level == 3  # max(3, 1)
    assert perm_store.get("alice", conv_id) is None


def test_grant_collision_keeps_owner_over_comment(db_uri: str) -> None:
    """COMMENT (5) is numerically above OWNER (4) but ranks below it."""
    account_store = SqlAlchemyAccountStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("alice@example.com", hash_password("password123"))
    conv_id = _conversation(db_uri)
    perm_store.grant("alice", conv_id, level=5)  # old has comment
    perm_store.grant("alice@example.com", conv_id, level=4)  # new owns it

    remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        force=True,
    )

    merged = perm_store.get("alice@example.com", conv_id)
    assert merged is not None and merged.level == 4


def test_refuses_existing_new_without_force(db_uri: str) -> None:
    """Mapping onto an existing distinct NEW id is refused unless --force."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("alice@example.com", hash_password("password123"))

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        force=False,
    )

    assert report.refused == ["alice -> alice@example.com"]
    # Both rows untouched.
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is not None


def test_skipped_missing_old_user(db_uri: str) -> None:
    """An old id with no users row is recorded in skipped_missing."""
    report = remap_identities(
        get_or_create_engine(db_uri),
        {"ghost": "ghost@example.com"},
        dry_run=False,
    )
    assert report.skipped_missing == ["ghost"]
    assert report.per_table == {}


# ── CLI wrapper ───────────────────────────────────────────────────


def test_cli_dry_run_by_default(db_uri: str) -> None:
    """``migrate-to-oidc`` without --commit is a dry run that changes nothing."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"), is_admin=True)

    result = CliRunner().invoke(
        cli,
        ["debug", "migrate-accounts-to-oidc", db_uri, "--domain", "example.com"],
    )

    assert result.exit_code == 0, result.output
    assert "DRY RUN" in result.output
    assert "alice  ->  alice@example.com" in result.output
    # Surfaces the IdP-email-mismatch reminder so the operator verifies
    # the targets match what their IdP returns before committing.
    assert "must match the email your IdP returns" in result.output
    # No --commit → unchanged.
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None


def test_cli_commit_applies(db_uri: str) -> None:
    """``--commit`` applies the remap."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"), is_admin=True)

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--commit",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "COMMITTED" in result.output
    assert account_store.get_user("alice") is None
    assert account_store.get_user("alice@example.com") is not None


def test_cli_reports_a_user_refused_for_their_spaces(db_uri: str, tmp_path) -> None:
    """``--space-dir`` names the server's spaces, and a refused user is reported."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    _space_service(db_uri, store, "alice").create("Synthetic board")

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--space-dir",
            str(tmp_path / "spaces"),
            "--commit",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "REFUSED (has spaces" in result.output
    assert account_store.get_user("alice") is not None


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_cli_refuses_a_space_dir_that_is_not_a_directory(db_uri: str, tmp_path, kind: str) -> None:
    """A mistyped ``--space-dir`` fails before anything changes, instead of skipping the
    space check and cutting a space owner off from their spaces."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    space = _space_service(db_uri, store, "alice").create("Synthetic board")
    wrong = tmp_path / "spacez"
    if kind == "file":
        wrong.write_text("not a directory")

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--space-dir",
            str(wrong),
            "--commit",
        ],
    )

    assert result.exit_code != 0
    assert "--space-dir" in result.output
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None
    assert _space_service(db_uri, store, "alice").get(space["id"])["id"] == space["id"]
    assert not wrong.is_dir()


def test_cli_dry_run_writes_nothing_in_the_space_dir(db_uri: str, tmp_path) -> None:
    """The space check only reads: a dry run leaves the directory byte for byte as it was,
    stale index entries included."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    root = tmp_path / "spaces"
    store = LocalSpaceStore(str(root))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("bob", hash_password("password123"))
    service = _space_service(db_uri, store, "bob")
    # A marker whose space is gone: an ordinary owner page would repair it away.
    gone = service.create("Synthetic gone")
    shutil.rmtree(root / "spaces" / gone["id"])

    def snapshot() -> dict[str, bytes]:
        return {
            str(path.relative_to(root)): path.read_bytes() if path.is_file() else b"<dir>"
            for path in sorted(root.rglob("*"))
        }

    before = snapshot()
    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--space-dir",
            str(root),
        ],
    )

    assert result.exit_code == 0, result.output
    assert snapshot() == before


def test_cli_finds_the_spaces_where_the_servers_config_keeps_them(db_uri: str, tmp_path) -> None:
    """``--config`` checks the space location the server itself uses, so a space owner
    on a server whose spaces live outside the default directory is refused."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    config = tmp_path / "server" / "config.yaml"
    config.parent.mkdir()
    config.write_text("space_location: custom-spaces\n")
    store = LocalSpaceStore(str(config.parent / "custom-spaces"))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    space = _space_service(db_uri, store, "alice").create("Synthetic board")

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--config",
            str(config),
            "--commit",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "REFUSED (has spaces" in result.output
    assert account_store.get_user("alice") is not None
    assert _space_service(db_uri, store, "alice").get(space["id"])["id"] == space["id"]


def test_a_retired_gadget_location_setting_warns_and_is_ignored(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """A pre-rename ``gadget_location`` setting warns and changes nothing: spaces stay
    where ``space_location`` (or the default) says, never at the old value."""
    from omnigent.cli import _default_space_location, _load_config, _space_location

    config = tmp_path / "config.yaml"
    config.write_text("gadget_location: old-gadgets\n")
    cfg = _load_config(str(config))

    with caplog.at_level("WARNING", logger="omnigent.cli"):
        default = _space_location(cfg, str(config))
        moved = _space_location(
            {"gadget_location": "old-gadgets", "space_location": "new-spaces"}, None
        )

    assert default == _default_space_location()
    assert moved == "new-spaces"
    assert (
        "gadget_location has been retired; use space_location (the old value is ignored)"
        in caplog.text
    )


@pytest.mark.parametrize("config_text", ["port: 8000\n", "space_location: missing\n"])
def test_cli_stops_when_the_config_does_not_name_an_existing_space_directory(
    db_uri: str, tmp_path, monkeypatch: pytest.MonkeyPatch, config_text: str
) -> None:
    """A config without space_location leaves the location to the server's data
    directory, which this process can't see, and a named one must exist: either way the
    command changes nothing rather than skip the check."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    # The server's data directory differs from the migration's.
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "migration-data"))
    store = LocalSpaceStore(str(tmp_path / "server-data" / "spaces"))
    config = tmp_path / "server" / "config.yaml"
    config.parent.mkdir()
    config.write_text(config_text)
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    space = _space_service(db_uri, store, "alice").create("Synthetic board")

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--config",
            str(config),
            "--commit",
        ],
    )

    assert result.exit_code != 0
    assert "space" in result.output
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None
    assert _space_service(db_uri, store, "alice").get(space["id"])["id"] == space["id"]


@pytest.mark.parametrize("has_default_dir", [False, True], ids=["no_default", "default"])
def test_cli_without_a_space_option_works_as_before_spaces(
    db_uri: str, tmp_path, monkeypatch: pytest.MonkeyPatch, has_default_dir: bool
) -> None:
    """The command's form from before spaces still runs: it checks this machine's default
    space directory when there is one, and otherwise warns that spaces went unchecked."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("bob", hash_password("password123"))
    if has_default_dir:
        store = LocalSpaceStore(str(tmp_path / "data" / "spaces"))
        _space_service(db_uri, store, "alice").create("Synthetic board")

    result = CliRunner().invoke(
        cli,
        ["debug", "migrate-accounts-to-oidc", db_uri, "--domain", "example.com", "--commit"],
    )

    assert result.exit_code == 0, result.output
    assert account_store.get_user("bob@example.com") is not None
    if has_default_dir:
        # Alice owns a space there, so she is refused rather than cut off from it.
        assert "REFUSED (has spaces" in result.output
        assert account_store.get_user("alice") is not None
        assert "WARNING" not in result.output
    else:
        assert "space owners were not checked" in result.output
        assert account_store.get_user("alice@example.com") is not None


def test_cli_refuses_no_spaces_with_a_space_location(db_uri: str, tmp_path) -> None:
    """--no-spaces can't be combined with a location: one of them would be ignored."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--no-spaces",
            "--space-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code != 0
    assert "--no-spaces" in result.output


def test_cli_requires_a_mapping(db_uri: str) -> None:
    """With neither --domain nor --map, the command errors (nothing to do)."""
    result = CliRunner().invoke(cli, ["debug", "migrate-accounts-to-oidc", db_uri])
    assert result.exit_code != 0
    assert "nothing to migrate" in result.output


def test_cli_map_overrides_domain(db_uri: str) -> None:
    """An explicit --map pair wins over the --domain-derived mapping."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--map",
            "alice=alice@corp.com",
            "--no-spaces",
            "--commit",
        ],
    )

    assert result.exit_code == 0, result.output
    assert account_store.get_user("alice@corp.com") is not None
    assert account_store.get_user("alice@example.com") is None


@pytest.mark.parametrize("bad", ["aliceonly", "=new", "old="])
def test_cli_rejects_malformed_map(db_uri: str, bad: str) -> None:
    """``--map`` without a valid OLD=NEW shape is rejected."""
    result = CliRunner().invoke(cli, ["debug", "migrate-accounts-to-oidc", db_uri, "--map", bad])
    assert result.exit_code != 0


def test_remap_refuses_a_user_with_records_in_another_users_space(
    db_uri: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What they keep for other people's spaces (viewer-collection records, drafts, space
    sessions) is in their own files, under the old name; a marker their first such folder
    wrote says so in one read, without listing every space they worked on."""
    from omnigent.spaces.service import _mark_space_folders
    from omnigent.stores.space_store.local import LocalSpaceFiles, LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    registration = _space_service(db_uri, store, "alice").viewer.registration
    _mark_space_folders(store.user_files("alice", owner_registration=registration))
    listed: list[str] = []
    real = LocalSpaceFiles.list_page

    def list_page(self, path, **kwargs):  # type: ignore[no-untyped-def]
        listed.append(path)
        return real(self, path, **kwargs)

    monkeypatch.setattr(LocalSpaceFiles, "list_page", list_page)

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        space_store=store,
    )

    assert report.refused_spaces == ["alice -> alice@example.com"]
    assert not [path for path in listed if path.startswith("spaces")]
