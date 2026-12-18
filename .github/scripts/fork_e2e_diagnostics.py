"""Write pytest failure diagnostics as they happen in the fork UI lane."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

_LOG_NAMES = {"server.log", "runner.log", "mock_llm.log"}
_TAIL_BYTES = 64 * 1024


def log_tails(root: Path) -> str:
    """Return bounded tails of the newest matching logs under this suite's root."""
    if not root.is_dir():
        return ""
    recent: dict[str, tuple[float, Path]] = {}
    for path in root.rglob("*.log"):
        if path.name not in _LOG_NAMES or path.is_symlink():
            continue
        try:
            modified = path.stat().st_mtime
        except OSError:
            continue
        previous = recent.get(path.name)
        if previous is None or modified > previous[0]:
            recent[path.name] = (modified, path)
    chunks = []
    for name, (_, path) in sorted(recent.items()):
        try:
            with path.open("rb") as handle:
                end = handle.seek(0, os.SEEK_END)
                handle.seek(max(0, end - _TAIL_BYTES))
                tail = handle.read(_TAIL_BYTES).decode(errors="replace").splitlines()[-80:]
        except OSError:
            continue
        chunks.append(f"\n----- tail {name} -----\n" + "\n".join(tail))
    return "\n".join(chunks)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.when != "call" or report.outcome not in {"failed", "rerun"} or not report.longrepr:
        return
    root = os.environ.get("CI_E2E_TEMP_ROOT")
    extra = log_tails(Path(root)) if report.outcome == "failed" and root else ""
    block = f"\n===== {report.outcome} {report.nodeid} =====\n{report.longrepr}\n{extra}\n"
    print(block, flush=True)
    path = Path("artifacts/e2e-failures.txt")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(block)
