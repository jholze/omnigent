"""The provider_health migration (ph1a2b3c4d5e) adds one table and removes only it."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine


# AC-18
def test_upgrade_and_downgrade_touch_only_provider_health(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'test.db'}"
    engine = get_or_create_engine(uri)
    try:
        tables = set(sa.inspect(engine).get_table_names())
        columns = {column["name"] for column in sa.inspect(engine).get_columns("provider_health")}
        assert columns == {"workspace_id", "id", "target", "health", "updated_at"}
        config = _build_alembic_config(uri)
        command.downgrade(config, "mp1a2b3c4d5e")
        assert set(sa.inspect(engine).get_table_names()) == tables - {
            "provider_health",
            # Added by later migrations.
            "mcp_event_subscriptions",
            "mcp_tool_signals",
        }
        command.upgrade(config, "head")
        assert set(sa.inspect(engine).get_table_names()) == tables
    finally:
        engine.dispose()
        clear_engine_cache()
