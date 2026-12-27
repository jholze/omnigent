"""The mcp_event_subscriptions migration adds one table and removes only it."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.db_models import SqlMcpEventSubscription
from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_TABLE = "mcp_event_subscriptions"


def test_upgrade_and_downgrade_touch_only_the_subscriptions(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'test.db'}"
    engine = get_or_create_engine(uri)
    try:
        tables = set(sa.inspect(engine).get_table_names())
        columns = {column["name"] for column in sa.inspect(engine).get_columns(_TABLE)}
        assert columns == set(SqlMcpEventSubscription.__table__.columns.keys())
        config = _build_alembic_config(uri)
        command.downgrade(config, "ph1a2b3c4d5e")
        assert set(sa.inspect(engine).get_table_names()) == tables - {_TABLE}
        command.upgrade(config, "head")
        assert set(sa.inspect(engine).get_table_names()) == tables
    finally:
        engine.dispose()
        clear_engine_cache()
