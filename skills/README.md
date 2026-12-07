# Skill

`skills/surf-pal/` is a portable agent skill for the [surf-pal MCP server](../README.md).
It teaches the workflow the tools don't encode on their own: resolve a beach before
forecasting, treat the facing direction as a proposal, notice stale data and quota,
and answer with a decision instead of a data dump.

The skill is optional. The server works without it; installing it makes behavior
consistent across agents and clients.

## Install

Set up the server first ([main README](../README.md#install)), then copy the skill
directory somewhere your agent scans:

| Agent | Personal | Project |
| --- | --- | --- |
| Claude Code | `~/.claude/skills/` | `.claude/skills/` |
| OpenCode | `~/.config/opencode/skills/` | `.opencode/skills/` |
| Other | follow that agent's skill docs | |

```sh
cp -r skills/surf-pal ~/.claude/skills/
```

OpenCode also reads `~/.claude/skills`, so that single copy covers both. Restart
the agent, or reload skills, and ask something like "should I surf tomorrow?" — the
skill is selected by its description; there is nothing to invoke by name.

For a repo-local install, OpenCode can read this directory without copying: add
`"skills": ["./skills"]` to `opencode.json` (paths there are relative to the
working directory).

## What is inside

`surf-pal/SKILL.md` is the whole skill: entry points, the four-step new-beach
workflow, how to read a forecast, quota discipline and pitfalls. It refers to the
server's tools by name and deliberately does not copy the API reference, so server
changes don't leave the skill stale.

## Verify

`tests/test_skill.py` checks the frontmatter and that the core tools the skill
names still exist in the server. A renamed tool fails CI instead of quietly
misleading an agent.
