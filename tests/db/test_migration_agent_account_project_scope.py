"""The agent-account limit columns can be migrated up and down (NFR-035)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory

from omnigent.db import utils
from omnigent.db.db_models import SqlChatAgentAccount
from omnigent.db.utils import _build_alembic_config, clear_engine_cache
from omnigent.server import feature_flags
from omnigent.stores.approval_store import ApprovalStore
from omnigent.stores.chat_store.sqlalchemy_store import SqlAlchemyChatStore, encode_project_ids

_REVISION = "ps1a2b3c4d5e"
_PARENT = "dx1a2b3c4d5e"
_TABLE = "chat_agent_accounts"


def _migrate(uri: str, engine: sa.Engine, step, revision: str) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        step(config, revision)


def _schema(engine: sa.Engine) -> tuple[dict[str, set[str]], set[str]]:
    """Columns of every table, plus the account table's index names."""
    inspector = sa.inspect(engine)
    columns = {
        table: {column["name"] for column in inspector.get_columns(table)}
        for table in inspector.get_table_names()
    }
    indexes = {index["name"] for index in inspector.get_indexes(_TABLE)}
    return columns, indexes


def _scopes(engine: sa.Engine) -> list[tuple[str, object]]:
    with engine.connect() as conn:
        rows = conn.execute(sa.text(f"SELECT handle, project_ids FROM {_TABLE} ORDER BY handle"))
        return [tuple(row) for row in rows]


def test_project_scope_revision_follows_the_session_lines_drop() -> None:
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))

    assert script.get_revision(_REVISION).down_revision == _PARENT


def test_ac_035a_up_down_up_keeps_existing_accounts_unscoped(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'agent_project_scope.db'}"
    engine = sa.create_engine(uri)
    _migrate(uri, engine, command.upgrade, _PARENT)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                f"INSERT INTO {_TABLE} (workspace_id, id, principal_id, owner_id, display_name, "
                "handle, token_hash, token_prefix, secret_version, webhook_url, created_at) "
                "VALUES (0, :id, :principal, 'jens@bloopark.de', 'PM - FT Max', 'pm-ft-max', "
                "'hash', 'ogc_abcd', 1, '', 1)"
            ),
            {"id": uuid.uuid4().bytes, "principal": f"agent:{uuid.uuid4().hex}"},
        )
    before = _schema(engine)

    _migrate(uri, engine, command.upgrade, _REVISION)
    assert "project_ids" in _schema(engine)[0][_TABLE]
    assert _scopes(engine) == [("pm-ft-max", None)]

    _migrate(uri, engine, command.downgrade, _PARENT)
    assert _schema(engine) == before
    with engine.connect() as conn:
        assert conn.execute(sa.text(f"SELECT handle FROM {_TABLE}")).scalars().all() == [
            "pm-ft-max"
        ]

    _migrate(uri, engine, command.upgrade, _REVISION)
    assert _scopes(engine) == [("pm-ft-max", None)]

    engine.dispose()
    clear_engine_cache()


@pytest.mark.parametrize(
    "parent,revision,column,expected",
    [
        ("us5e6f7a8b9c", "mp1a2b3c4d5e", "mcp_preset", None),
        ("us9a0b1c2d3e", "am1a2b3c4d5e", "approval_member", True),
    ],
)
def test_account_defaults_up_down_up(
    tmp_path: Path,
    parent: str,
    revision: str,
    column: str,
    expected: object,
) -> None:
    uri = f"sqlite:///{tmp_path / 'agent_mcp_preset.db'}"
    engine = sa.create_engine(uri)
    _migrate(uri, engine, command.upgrade, parent)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                f"INSERT INTO {_TABLE} (workspace_id, id, principal_id, owner_id, display_name, "
                "handle, token_hash, token_prefix, secret_version, webhook_url, created_at) "
                "VALUES (0, :id, 'agent:one', 'owner', 'Bot', 'bot', 'hash', 'ogc_abcd', 1, '', 1)"
            ),
            {"id": uuid.uuid4().bytes},
        )
    before = _schema(engine)

    _migrate(uri, engine, command.upgrade, revision)
    with engine.connect() as conn:
        assert conn.execute(sa.text(f"SELECT {column} FROM {_TABLE}")).scalars().all() == [
            expected
        ]

    _migrate(uri, engine, command.downgrade, parent)
    assert _schema(engine) == before
    _migrate(uri, engine, command.upgrade, revision)
    with engine.connect() as conn:
        assert conn.execute(sa.text(f"SELECT handle FROM {_TABLE}")).scalars().all() == ["bot"]

    engine.dispose()
    clear_engine_cache()


def test_approval_membership_rollout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    uri = f"sqlite:///{tmp_path / 'membership.db'}"
    engine = sa.create_engine(uri)
    _migrate(uri, engine, command.upgrade, "us9a0b1c2d3e")
    # Use the actual parent schema without the store constructor upgrading it.
    monkeypatch.setitem(utils._engine_cache, uri, engine)
    flags = feature_flags.resolve_feature_flags({})
    monkeypatch.setattr(feature_flags, "_serving_feature_flags", lambda: flags)
    project = uuid.uuid4().hex
    account_id = uuid.uuid4().hex
    with sa.orm.Session(engine) as session:
        session.add(
            SqlChatAgentAccount(
                id=account_id,
                principal_id="agent:one",
                owner_id="owner",
                display_name="Bot",
                handle="bot",
                token_hash="hash",
                token_prefix="prefix",
                webhook_url="",
                created_at=1,
                project_ids=encode_project_ids([project]),
            )
        )
        session.commit()
    chat = SqlAlchemyChatStore(uri)
    approvals = ApprovalStore(uri)
    assert chat.account_for_token_hash("hash").approval_member is True
    assert approvals.member_for_account(account_id, project) is not None
    assert approvals.member_project_ids(account_id) == [project]
    assert [member.account_id for member in approvals.project_members(project)] == [account_id]

    def unavailable() -> feature_flags.FeatureFlags:
        raise RuntimeError("flag provider unavailable")

    with monkeypatch.context() as outage:
        outage.setattr(feature_flags, "_serving_feature_flags", unavailable)
        assert approvals.project_members(project) == []
        assert approvals.member_for_account(account_id, project) is None
        assert approvals.member_project_ids(account_id) == []
        assert approvals.scoped_project_ids(account_id) == [project]
        recipients = approvals.project_members(project, include_unscoped=True)
        assert [member.account_id for member in recipients] == [account_id]
    assert "approval_member" not in _schema(engine)[0][_TABLE]
    _migrate(uri, engine, command.upgrade, "am1a2b3c4d5e")
    flags = feature_flags.resolve_feature_flags(
        {feature_flags.FEATURES_ENV_VAR: "agent_approval_membership"}
    )
    assert chat.list_active_agent_accounts()[0].approval_member is True
    assert [member.account_id for member in approvals.project_members(project)] == [account_id]
    engine.dispose()
