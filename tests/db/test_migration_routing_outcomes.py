"""Tests for the routing_outcomes migration (zb1c2d3e4f5a).

Verifies the migration creates ``routing_outcomes`` with the expected schema,
that the unique index on ``(workspace_id, decision_id)`` is enforced, and
that the upgrade/downgrade round-trip is clean.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_REVISION = "zb1c2d3e4f5a"
_PREVIOUS = "us4d5e6f7a8b"


@pytest.fixture
def db_engine(tmp_path: Path) -> Engine:
    uri = f"sqlite:///{tmp_path / 'test.db'}"
    engine = get_or_create_engine(uri)
    try:
        yield engine
    finally:
        engine.dispose()
        clear_engine_cache()


def test_migration_creates_routing_outcomes_table(db_engine: Engine) -> None:
    """``routing_outcomes`` exists after migrating to head."""
    assert "routing_outcomes" in sa.inspect(db_engine).get_table_names()


def test_routing_outcomes_columns(db_engine: Engine) -> None:
    """``routing_outcomes`` has the expected column set."""
    columns = {c["name"] for c in sa.inspect(db_engine).get_columns("routing_outcomes")}
    assert columns == {
        "workspace_id",
        "id",
        "decision_id",
        "session_id",
        "harness",
        "model",
        "ci_result",
        "review_result",
        "rework_count",
        "cost_usd",
        "cost_at_decision_usd",
        "quality",
        "recorded_at",
    }


def test_routing_outcomes_unique_index_enforced(db_engine: Engine) -> None:
    """Duplicate (workspace_id, decision_id) is rejected by the unique index."""
    table = sa.Table("routing_outcomes", sa.MetaData(), autoload_with=db_engine)
    shared = {
        "workspace_id": 1,
        "decision_id": "dec-dupe",
        "session_id": "s",
        "harness": "h",
        "model": "m",
        "recorded_at": 1,
    }
    with db_engine.begin() as conn:
        conn.execute(table.insert().values(id="id-1", **shared))
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(table.insert().values(id="id-2", **shared))


def test_routing_outcomes_different_workspace_allowed(db_engine: Engine) -> None:
    """Same decision_id on a different workspace is a separate row."""
    table = sa.Table("routing_outcomes", sa.MetaData(), autoload_with=db_engine)
    base = {
        "decision_id": "dec-x",
        "session_id": "s",
        "harness": "h",
        "model": "m",
        "recorded_at": 1,
    }
    with db_engine.begin() as conn:
        conn.execute(table.insert().values(id="id-1", workspace_id=1, **base))
        conn.execute(table.insert().values(id="id-2", workspace_id=2, **base))
    with db_engine.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(table)).scalar_one() == 2


def test_routing_outcomes_downgrade_and_reupgrade(tmp_path: Path) -> None:
    """Downgrading drops ``routing_outcomes``; re-upgrading restores it."""
    from alembic import command

    uri = f"sqlite:///{tmp_path / 'downgrade.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)
    try:
        assert "routing_outcomes" in sa.inspect(engine).get_table_names()

        with engine.begin() as conn:
            config.attributes["connection"] = conn
            command.downgrade(config, _PREVIOUS)

        assert "routing_outcomes" not in sa.inspect(engine).get_table_names()

        with engine.begin() as conn:
            config.attributes["connection"] = conn
            command.upgrade(config, _REVISION)

        assert "routing_outcomes" in sa.inspect(engine).get_table_names()
    finally:
        engine.dispose()
        clear_engine_cache()
