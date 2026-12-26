"""SQL store for provider health, so breaker state survives a server restart (AC-18)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlProviderHealth, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)


def _row_id(target: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(target, sort_keys=True).encode()).hexdigest()


class ProviderHealthStore:
    """Rows are ``(target, health)`` JSON objects of the current workspace."""

    def __init__(self, storage_location: str) -> None:
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.provider_health_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.provider_health_store", immediate=True
        )

    def load(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        with self._session("load_provider_health") as session:
            rows = session.execute(
                select(SqlProviderHealth.target, SqlProviderHealth.health).where(
                    SqlProviderHealth.workspace_id == current_workspace_id()
                )
            ).all()
        return [(json.loads(target), json.loads(health)) for target, health in rows]

    def save(
        self, rows: Iterable[tuple[Mapping[str, Any], Mapping[str, Any] | None]], now: int
    ) -> None:
        """Write each target's health; ``None`` deletes the row."""
        pending = [(_row_id(target), target, health) for target, health in rows]

        def write(session: Session) -> None:
            for row_id, target, health in pending:
                if health is None:
                    session.execute(
                        delete(SqlProviderHealth).where(
                            SqlProviderHealth.workspace_id == current_workspace_id(),
                            SqlProviderHealth.id == row_id,
                        )
                    )
                    continue
                session.merge(
                    SqlProviderHealth(
                        workspace_id=current_workspace_id(),
                        id=row_id,
                        target=json.dumps(target, sort_keys=True),
                        health=json.dumps(health, sort_keys=True),
                        updated_at=now,
                    )
                )

        run_write_transaction(self._session_immediate, "save_provider_health", write)
