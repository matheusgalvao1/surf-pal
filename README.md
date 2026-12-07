# Surf Pal

An MCP server that turns [Stormglass](https://stormglass.io) marine data into surf
forecast answers: waves, swell, wind, tide and water temperature, scored 0-10 with
a plain-language reason.

```
surf_forecast(spot="itacoatiara")
  -> 7.2 ft SSE, 12 s swell, 3 kn offshore
     score 9.6 / 10 "epic"   best window Mon 20:00 - Tue 02:00
```

Any MCP-capable agent can use it over stdio. The server fetches one wide forecast
snapshot per spot (240 h for one credit), caches it on disk, and answers every
follow-up question from that copy - so the free tier's 10 requests/day go a long
way. The copy is refreshed by the first call after it turns 3 hours old; asking
about a new break, or for tide and sun, is what else costs a request.

## What it adds over calling the API

Stormglass returns seventeen parameters per hour, per model, in SI units, in UTC,
with no notion of a break. This server does the interpretation once,
deterministically:

* **Break-relative judgement** - is the wind offshore for *this* beach, is the
  swell inside its window?
* **A single 0-10 score** with the factors behind it, so the answer can be
  explained or argued with.
* **A best window** and a per-day rollup, not 240 raw rows to reason over.
* **Local time and surf units** - "Saturday 06:00, 4 ft, 8 kn" instead of
  `2026-12-13T09:00:00+00:00`, `1.2`, `4.1`.
* **Model spread** - every model comes back in the same request, so each hour
  carries a confidence label for free.
* **Beach names without a second tool** - `find_spot` resolves "Mariscal,
  Bombinhas" and `describe_spot` works out which way it faces, so the model never
  has to invent coordinates or guess the orientation.

## Tools

| Tool | Answers | Cost |
| --- | --- | --- |
| `surf_forecast` | Should I surf, where, and when? | 1 request, 0 if cached |
| `tide_extremes` | When are high and low tide? | 1 |
| `tide_sea_level` | Is the tide rising or falling? | 1 |
| `astronomy` | Sunrise, sunset, dawn and moon | 1 |
| `fetch_point_data` | Anything else (currents, visibility, history) | 1 |
| `get_elevation` | How deep is the break? | 1 |
| `find_spot` | Where is this beach? Keyless OSM lookup | 0 |
| `describe_spot` | Which way does it face, and what is it called? | 0 |
| `find_tide_stations` | How close is the tide station? | 0 |
| `list_spots` | Which breaks are saved by name? | 0 |
| `save_spot` | Save or update your beach, with its orientation | 0 |
| `set_default_spot` | Make a saved break the daily default | 0 |
| `check_api_key` | Key valid? How much quota left? | 0 |

Typical flow: `list_spots` → `surf_forecast` → `tide_extremes` or `astronomy` when
time of day matters. For a new beach: `find_spot` → confirm → `describe_spot` →
`save_spot` → `surf_forecast`.

## Install

The server is on PyPI, so there is nothing to clone: your MCP client runs it with
`uvx`, which comes with [uv](https://docs.astral.sh/uv/) and caches the package on
first use.

Get a key at <https://stormglass.io> (free tier: 10 requests/day).

To work from source instead:

```sh
git clone https://github.com/matheusgalvao1/surf-pal
cd surf-pal
uv sync
cp .env.example .env      # paste your key
```

Save your break once and set it as the default, then a bare `surf_forecast()` call
checks it - no coordinates to remember. You can ask the agent to do it ("save my
beach: Praia do Rosa, it faces east") or edit `spots.json` yourself. See
[docs/setup.md](docs/setup.md#saved-spots).

## Connect your client

Installed from PyPI, the whole config is:

```json
{
  "mcpServers": {
    "surf-pal": {
      "command": "uvx",
      "args": ["surf-pal"],
      "env": {
        "STORMGLASS_API_KEY": "your-key-here",
        "SURF_PAL_TIMEZONE": "America/Sao_Paulo"
      }
    }
  }
}
```

Pin a version with `"args": ["surf-pal@0.1.0"]`. With `uvx` the key must be in the
client's `env`; there is no project `.env` to fall back on.

From a clone, use the absolute path to `uv`, because GUI clients don't load your
shell profile. The key can then live in `env` or in the project's `.env`:

```json
{
  "mcpServers": {
    "surf-pal": {
      "command": "/absolute/path/to/uv",
      "args": ["run", "--directory", "/absolute/path/to/surf-pal", "surf-pal"],
      "env": { "SURF_PAL_TIMEZONE": "America/Sao_Paulo" }
    }
  }
}
```

Config key names differ slightly between clients; the command, args and
environment are what matter.

See [docs/setup.md](docs/setup.md) for every environment variable, the saved-spot
file format, and troubleshooting.

## Use it as a skill

The repo also ships an agent skill in [`skills/surf-pal/`](skills/surf-pal/SKILL.md)
that teaches the workflow around the tools: resolve a beach before forecasting,
treat the facing direction as a proposal, notice stale data and quota, and answer
with a decision instead of a data dump. The server works without it; the skill keeps
behavior consistent across agents.

Install it with the [GitHub CLI](https://cli.github.com):

```sh
gh skill install matheusgalvao1/surf-pal surf-pal --agent claude-code --scope user
```

Swap `--agent` for `opencode`, `cursor`, `codex`, `github-copilot` and others.
`--scope user` installs everywhere; the default, `project`, stays inside the
current repository. Pin a release with `surf-pal@v0.1.0`, and refresh later with
`gh skill update surf-pal`.

Without `gh`, copy the directory into your agent's skills folder:

```sh
cp -r skills/surf-pal ~/.claude/skills/   # Claude Code and OpenCode both read this
```

OpenCode can also read the repo directly with `"skills": ["./skills"]`. The
skill's `references/` folder holds the deeper material: field-by-field
interpretation, the exact quota rules, and troubleshooting.

## Documentation

| Document | Contents |
| --- | --- |
| [docs/setup.md](docs/setup.md) | Install, client config, environment, spots, troubleshooting |
| [docs/tools.md](docs/tools.md) | Every tool: parameters, response fields, examples |
| [docs/scoring.md](docs/scoring.md) | How the 0-10 score, ratings and confidence work |
| [docs/quota.md](docs/quota.md) | Request economics, caching, staying inside 10/day |
| [docs/release.md](docs/release.md) | Maintainer runbook: versioning, PyPI, tags |

## Contributing

[AGENTS.md](AGENTS.md) is the contributor guide: layout, commands, conventions and
the docs/skill sync contract that CI enforces. In short — lint, format, test, and
update the skill's references when public behavior changes.

## Data and attribution

Forecast, tide and astronomy data come from [Stormglass](https://stormglass.io)
and are subject to their terms. Beach names, coordinates and coastline geometry
come from [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors,
available under the ODbL; results shown by this server are derived from that data,
and any display of them should credit "© OpenStreetMap contributors".

Code is MIT licensed (see [LICENSE](LICENSE)). Lookup results are not stored in
the repository; `spots.json` is yours and is git-ignored.

## Project layout

```
src/surf_pal/
  server.py    MCP server, tools and response shaping
  client.py    Stormglass HTTP client: typed errors, quota, cache
  store.py     on-disk forecast snapshots
  surf.py      scoring, ratings, explanation strings
  units.py     unit systems, compass points, wind/swell relations
  timeutil.py  time parsing, timezone-aware labels, window caps
  config.py    environment settings and spot loading
  osm.py       keyless geocoding and coastline orientation (OSM)
  geo.py       distance and station bounding boxes
skills/
  surf-pal/    portable agent skill (SKILL.md + references/)
tests/         unit and end-to-end tests against a mocked API
```

Tests never touch the network or your quota: `uv run pytest -q`.
