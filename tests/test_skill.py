"""The shipped skill must stay in sync with the server it documents."""

from __future__ import annotations

import re
from pathlib import Path

import surf_pal.server as server

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "surf-pal" / "SKILL.md"
SKILL_README = ROOT / "skills" / "README.md"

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


def _frontmatter(text: str) -> dict[str, str]:
    assert text.startswith("---\n"), "SKILL.md must start with YAML frontmatter"
    _, raw, _body = text.split("---", 2)
    fields: dict[str, str] = {}
    for line in raw.strip().splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields


def _body(text: str) -> str:
    _, _, body = text.split("---", 2)
    return body


def test_skill_has_valid_frontmatter() -> None:
    fields = _frontmatter(SKILL.read_text(encoding="utf-8"))
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", fields["name"])
    assert fields["name"] == "surf-pal"

    description = fields["description"]
    assert 80 <= len(description) <= 1024
    assert "surf" in description.lower()
    # The skill is useless without the server, so the description says so.
    assert "MCP server" in description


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


def test_skill_readme_explains_installation() -> None:
    text = SKILL_README.read_text(encoding="utf-8")
    assert "~/.claude/skills/" in text
    assert "SKILL.md" in text
