"""Heartbeat expiry and retention of concurrent session runs."""

import pytest

from omnigent.ci_runs.model import CiRun
from omnigent.server import ci_runs


def test_stalled_run_can_recover(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 119
    monkeypatch.setattr(ci_runs, "time", lambda: now)
    run = CiRun(
        run_id="a", name="unit", started_at=0, updated_at=0, status="running", eta_seconds=4
    )
    try:
        ci_runs.store_ci_run("heartbeat", run)
        assert ci_runs.ci_runs_for("heartbeat") == [run]
        now = 120
        (stalled,) = ci_runs.ci_runs_for("heartbeat")
        assert (
            stalled.status == "stalled"
            and stalled.finished_at == 0
            and stalled.eta_seconds is None
        )
        fresh = run.model_copy(update={"updated_at": now})
        ci_runs.store_ci_run("heartbeat", fresh)
        assert ci_runs.store_ci_run("heartbeat", run) == (fresh, False)
        assert ci_runs.ci_runs_for("heartbeat") == [fresh]
    finally:
        ci_runs.forget_session("heartbeat")


def test_active_runs_survive_eviction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ci_runs, "time", lambda: 1)
    runs = [
        CiRun(run_id=str(index), name="unit", started_at=0, updated_at=1, status="running")
        for index in range(17)
    ]
    try:
        for run in runs:
            ci_runs.store_ci_run("retention", run)
        assert ci_runs.ci_runs_for("retention") == runs
        ci_runs.store_ci_run("retention", runs[1].model_copy(update={"status": "no_tests"}))
        assert ci_runs.ci_runs_for("retention") == [runs[0], *runs[2:]]
    finally:
        ci_runs.forget_session("retention")
