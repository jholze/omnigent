"""The mcp_event_subscriptions migration adds one table and leaves everything else alone."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory

from omnigent.db.db_models import SqlMcpEventSubscription
from omnigent.db.utils import _build_alembic_config
from tests._helpers.migrations import scratch_migration_engine

_TABLE = "mcp_event_subscriptions"
_REVISION = "ev1a2b3c4d5e"
_PARENT = "ph1a2b3c4d5e"


def _sample(column: sa.Column[Any]) -> object:
    """A value that fits *column*."""
    if isinstance(column.type, sa.LargeBinary):
        return b"\x01" * 16
    if isinstance(column.type, sa.Boolean):
        return True
    if isinstance(column.type, sa.Integer):
        return 1
    if isinstance(column.type, sa.Float | sa.Numeric):
        return 1.5
    return "x"


def _tables(engine: sa.Engine) -> dict[str, sa.Table]:
    """Every application table; full-text search tables hold no data of their own."""
    names = [
        name
        for name in sa.inspect(engine).get_table_names()
        if "fts" not in name and name != "alembic_version"
    ]
    metadata = sa.MetaData()
    metadata.reflect(engine, only=names)
    return dict(metadata.tables)


def _seed(engine: sa.Engine) -> None:
    """Put one row into every table of the predecessor revision."""
    with engine.begin() as conn:
        # Generic values cannot satisfy each table's own list of allowed words.
        conn.execute(sa.text("PRAGMA ignore_check_constraints = ON"))
        for table in _tables(engine).values():
            conn.execute(table.insert().values({c.name: _sample(c) for c in table.columns}))


def _snapshot(engine: sa.Engine) -> dict[str, Any]:
    """Definition and rows of every table except the new one."""
    with engine.connect() as conn:
        ddl = {
            (kind, name): sql
            for kind, name, table, sql in conn.execute(
                sa.text("SELECT type, name, tbl_name, sql FROM sqlite_master")
            )
            if table != _TABLE
        }
        rows = {
            name: [tuple(row) for row in conn.execute(table.select())]
            for name, table in _tables(engine).items()
            if name != _TABLE
        }
    return {"ddl": ddl, "rows": rows}


def test_the_revision_follows_provider_health() -> None:
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    assert script.get_revision(_REVISION).down_revision == _PARENT


@pytest.mark.parametrize("existing", [False, True], ids=["fresh", "existing-data"])
def test_upgrade_downgrade_upgrade_changes_nothing_else(tmp_path: Path, existing: bool) -> None:
    start = _PARENT if existing else "base"
    with scratch_migration_engine(tmp_path / "test.db", start, root_uri=None) as engine:
        config = _build_alembic_config(str(engine.url))
        before = None
        if existing:
            _seed(engine)
            before = _snapshot(engine)
            assert all(before["rows"].values())

        command.upgrade(config, _REVISION)
        columns = {column["name"] for column in sa.inspect(engine).get_columns(_TABLE)}
        assert columns == set(SqlMcpEventSubscription.__table__.columns.keys())
        assert "account_generation" in columns
        upgraded = _snapshot(engine)
        assert before is None or upgraded == before
        table = _tables(engine)[_TABLE]
        with engine.begin() as conn:
            conn.execute(table.insert().values({c.name: _sample(c) for c in table.columns}))

        command.downgrade(config, "-1")
        assert not sa.inspect(engine).has_table(_TABLE)
        assert _snapshot(engine) == upgraded

        command.upgrade(config, _REVISION)
        assert _snapshot(engine) == upgraded
        with engine.connect() as conn:
            assert conn.execute(table.select()).all() == []
            assert conn.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalars().all() == [_REVISION]
