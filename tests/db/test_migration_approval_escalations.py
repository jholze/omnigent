"""The approval revision creates the escalation table with its call fingerprint."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache

_REVISION = "ap1a2b3c4d5e"
_PARENT = "us3c4d5e6f7a"


def _migrate(uri: str, engine: sa.Engine, revision: str, *, down: bool = False) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        (command.downgrade if down else command.upgrade)(config, revision)


def test_ac_aap_008_upgrade_adds_call_fingerprint_and_downgrade_drops_the_tables(
    tmp_path: Path,
) -> None:
    """AC-AAP-008: escalations carry ``call_fingerprint``; one step down removes the tables."""
    uri = f"sqlite:///{tmp_path / 'approvals.db'}"
    engine = sa.create_engine(uri)
    try:
        _migrate(uri, engine, _REVISION)
        columns = {c["name"] for c in sa.inspect(engine).get_columns("approval_escalations")}
        _migrate(uri, engine, _PARENT, down=True)
        tables = set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()
        clear_engine_cache()

    assert "call_fingerprint" in columns
    assert {"approval_escalations", "approval_audit"}.isdisjoint(tables)
