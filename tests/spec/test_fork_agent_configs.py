from pathlib import Path

import pytest

from omnigent.spec import load

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("bundle_path", "agent_name"),
    [
        ("agents/lead", "omnigent_lead"),
        ("agent-configs/omnigent-reviewer", "omnigent-reviewer"),
        ("agent-configs/ux-builder", "ux-builder"),
        ("agent-configs/ux-reviewer", "ux-reviewer"),
    ],
)
def test_fork_agent_bundle_loads(bundle_path: str, agent_name: str) -> None:
    spec = load(REPO_ROOT / bundle_path, expand_env=False)
    assert spec.name == agent_name
