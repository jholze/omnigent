"""ECC-adapted skills load correctly with valid frontmatter and attribution."""

import json
import re
from pathlib import Path

import pytest
from jsonschema import validate

from omnigent.tools.builtins.spawn import SysSessionCreateTool
from omnigent.tools.builtins.timer import SysTimerSetTool

SKILLS_DIR = Path(__file__).parent.parent.parent / "omnigent" / "resources" / "skills"

ECC_SKILLS = ["santa-method", "loop-design-check", "canary-watch"]


@pytest.mark.parametrize("skill_name", ECC_SKILLS)
def test_ecc_skill_exists(skill_name: str) -> None:
    """ECC-adapted skills are present in omnigent/resources/skills/."""
    skill_dir = SKILLS_DIR / skill_name
    assert skill_dir.exists(), f"Skill directory {skill_name} not found"
    skill_md = skill_dir / "SKILL.md"
    assert skill_md.exists(), f"SKILL.md not found for {skill_name}"


@pytest.mark.parametrize("skill_name", ECC_SKILLS)
def test_ecc_skill_frontmatter(skill_name: str) -> None:
    """ECC-adapted skills have valid YAML frontmatter."""
    skill_md = SKILLS_DIR / skill_name / "SKILL.md"
    content = skill_md.read_text()

    assert content.startswith("---"), f"{skill_name}: must start with frontmatter"

    # Find closing frontmatter marker
    lines = content.split("\n")
    closing_index = None
    for i in range(1, len(lines)):
        if lines[i] == "---":
            closing_index = i
            break

    assert closing_index is not None, f"{skill_name}: frontmatter not closed"

    # Parse frontmatter
    import yaml

    frontmatter_text = "\n".join(lines[1:closing_index])
    frontmatter = yaml.safe_load(frontmatter_text)

    # Check required fields
    assert "name" in frontmatter, f"{skill_name}: missing 'name' in frontmatter"
    assert frontmatter["name"] == skill_name, f"{skill_name}: name mismatch in frontmatter"
    assert "description" in frontmatter, f"{skill_name}: missing 'description' in frontmatter"
    assert isinstance(frontmatter["description"], str), (
        f"{skill_name}: description must be a string"
    )
    assert len(frontmatter["description"]) > 0, f"{skill_name}: description cannot be empty"


@pytest.mark.parametrize("skill_name", ECC_SKILLS)
def test_ecc_skill_has_content(skill_name: str) -> None:
    """ECC-adapted skills have markdown content after frontmatter."""
    skill_md = SKILLS_DIR / skill_name / "SKILL.md"
    content = skill_md.read_text()

    # Find frontmatter closing
    lines = content.split("\n")
    closing_index = None
    for i in range(1, len(lines)):
        if lines[i] == "---":
            closing_index = i
            break

    assert closing_index is not None

    # Content must exist after frontmatter
    body = "\n".join(lines[closing_index + 1 :]).strip()
    assert len(body) > 0, f"{skill_name}: no content after frontmatter"
    assert body.startswith("#"), f"{skill_name}: content should start with markdown heading"


@pytest.mark.parametrize("skill_name", ECC_SKILLS)
def test_ecc_skill_has_attribution(skill_name: str) -> None:
    """ECC-adapted skills include ECC attribution and rewritten notice."""
    skill_md = SKILLS_DIR / skill_name / "SKILL.md"
    content = skill_md.read_text()

    # Must mention ECC and rewritten
    assert "ECC" in content, f"{skill_name}: missing ECC reference"
    assert "https://github.com/affaan-m/ECC" in content, f"{skill_name}: missing ECC GitHub URL"
    assert "MIT License" in content or "MIT" in content, (
        f"{skill_name}: missing MIT license mention"
    )

    # Must indicate it was rewritten
    assert "rewritten" in content.lower() or "adapted" in content.lower(), (
        f"{skill_name}: must indicate code was rewritten/adapted from ECC"
    )

    # Must reference v2.2.3
    assert "2.2.3" in content, f"{skill_name}: must reference ECC v2.2.3"


def test_notice_includes_ecc_mit_attribution() -> None:
    """NOTICE file includes ECC MIT License attribution."""
    notice_path = SKILLS_DIR.parent.parent.parent / "NOTICE"
    assert notice_path.exists(), "NOTICE file not found"

    content = notice_path.read_text()
    assert "ECC" in content, "NOTICE missing ECC reference"
    assert "https://github.com/affaan-m/ECC" in content, "NOTICE missing ECC GitHub URL"
    assert "Copyright (c) 2026 Affaan Mustafa" in content, "NOTICE missing ECC copyright"
    assert "mit license" in content.lower(), "NOTICE missing MIT license mention"


def test_ecc_skills_names() -> None:
    """ECC-adapted skills are named correctly."""
    expected_names = {"santa-method", "loop-design-check", "canary-watch"}
    actual_dirs = {
        d.name for d in SKILLS_DIR.iterdir() if d.is_dir() and not d.name.startswith(".")
    }

    # Check all ECC skills are present
    for skill in expected_names:
        assert skill in actual_dirs, f"ECC skill {skill} not found in {SKILLS_DIR}"


@pytest.mark.parametrize(
    ("skill_name", "example_heading", "tool"),
    [
        ("canary-watch", "Integration with Omnigent", SysTimerSetTool()),
        ("santa-method", "Working Example in Omnigent", SysSessionCreateTool()),
    ],
)
def test_ecc_skill_tool_example_matches_runtime_schema(skill_name, example_heading, tool) -> None:
    skill = (SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")
    section = skill.split(f"## {example_heading}\n", 1)[1].split("\n## ", 1)[0]
    example = re.search(r"^```json\n(.+?)\n```$", section, re.MULTILINE | re.DOTALL)
    assert example is not None
    validate(json.loads(example[1]), tool.get_schema()["function"]["parameters"])
