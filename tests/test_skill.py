"""The shipped skill must stay in sync with the server it documents."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

import surf_pal.server as server

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "skills" / "surf-pal"
SKILL = SKILL_DIR / "SKILL.md"
REFERENCES = SKILL_DIR / "references"

CORE_TOOLS = {
    "surf_forecast",
    "find_spot",
    "describe_spot",
    "save_spot",
    "list_spots",
    "tide_extremes",
    "astronomy",
}

#: Things that look like a tool name rather than a response field.
TOOL_SUFFIXES = (
    "_spot",
    "_spots",
    "_forecast",
    "_extremes",
    "_level",
    "_data",
    "_elevation",
    "_key",
    "_stations",
)


FRONTMATTER = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)


def _frontmatter(text: str) -> dict[str, str]:
    match = FRONTMATTER.match(text)
    assert match, "SKILL.md must start with YAML frontmatter"
    fields = yaml.safe_load(match.group(1))
    assert isinstance(fields, dict)
    return fields


def _body(text: str) -> str:
    match = FRONTMATTER.match(text)
    assert match, "SKILL.md must start with YAML frontmatter"
    return text[match.end() :]


def test_skill_has_valid_frontmatter() -> None:
    fields = _frontmatter(SKILL.read_text(encoding="utf-8"))
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", fields["name"])
    assert fields["name"] == SKILL.parent.name

    description = fields["description"]
    assert 80 <= len(description) <= 1024
    assert "surf" in description.lower()
    # Naming the server keeps generic surf questions from being answered
    # from memory, and the requirement itself lives in `compatibility`.
    assert "MCP server" in description

    # Optional per the spec, but present here because the skill needs a server.
    compatibility = fields["compatibility"]
    assert 1 <= len(compatibility) <= 500
    assert "MCP server" in compatibility
    assert fields["license"] == "MIT"


def test_skill_stays_small_enough_to_load() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert len(text.splitlines()) < 500


def test_skill_names_the_core_tools() -> None:
    body = _body(SKILL.read_text(encoding="utf-8"))
    missing = {tool for tool in CORE_TOOLS if tool not in body}
    assert not missing, f"skill no longer mentions: {sorted(missing)}"


async def test_every_tool_the_skill_names_exists() -> None:
    tools = {tool.name for tool in await server.mcp.list_tools()}
    body = _body(SKILL.read_text(encoding="utf-8"))
    named = {token for token in re.findall(r"`([^`]+)`", body) if token.endswith(TOOL_SUFFIXES)}
    assert named, "expected the skill to reference tools in backticks"
    unknown = named - tools
    assert not unknown, f"skill references tools that do not exist: {sorted(unknown)}"


def test_skill_points_at_every_reference_and_no_more() -> None:
    body = _body(SKILL.read_text(encoding="utf-8"))
    linked = set(re.findall(r"references/[a-z0-9-]+\.md", body))
    on_disk = {f"references/{path.name}" for path in REFERENCES.glob("*.md")}
    assert on_disk, "expected at least one reference document"
    assert linked == on_disk, (
        f"SKILL.md and references/ disagree: linked={sorted(linked)} on_disk={sorted(on_disk)}"
    )


def test_references_are_readable_documents() -> None:
    for path in sorted(REFERENCES.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        assert text.startswith("# "), f"{path.name} needs a level-one title"
        assert 10 <= len(text.splitlines()) < 300, f"{path.name} is an odd size"
        assert "TODO" not in text
