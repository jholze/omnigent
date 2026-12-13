"""The mcp_tool_signals revision creates the table with its indexes and drops it on downgrade."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache

_REVISION = "mf1a2b3c4d5e"
_PARENT = "us4d5e6f7a8b"


def _migrate(uri: str, engine: sa.Engine, revision: str, *, down: bool = False) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        (command.downgrade if down else command.upgrade)(config, revision)


def test_upgrade_creates_mcp_tool_signals_and_downgrade_drops_it(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'signals.db'}"
    engine = sa.create_engine(uri)
    try:
        _migrate(uri, engine, _REVISION)
        inspector = sa.inspect(engine)
        columns = {column["name"] for column in inspector.get_columns("mcp_tool_signals")}
        indexes = {index["name"] for index in inspector.get_indexes("mcp_tool_signals")}
        _migrate(uri, engine, _PARENT, down=True)
        tables = set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()
        clear_engine_cache()

    assert {"owner_key", "fingerprint", "arg_keys", "intent", "error_template"} <= columns
    assert not {"arguments", "args", "body"} & columns
    assert indexes == {"ix_mcp_tool_signals_owner_time", "ix_mcp_tool_signals_time"}
    assert "mcp_tool_signals" not in tables
