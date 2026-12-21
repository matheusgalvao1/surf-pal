# Surf Pal

An MCP server that turns marine forecasts - from [Stormglass](https://stormglass.io)
or keyless [Open-Meteo](https://open-meteo.com) - into surf forecast answers: waves,
swell, wind, tide and water temperature, scored 0-10 with a plain-language reason.

```
surf_forecast(spot="itacoatiara")
  -> 7.2 ft SSE, 12 s swell, 3 kn offshore
     score 9.6 / 10 "epic"   best window Mon 20:00 - Tue 02:00
```

Any MCP-capable agent can use it over stdio. One wide forecast fetch per spot is
cached on disk, so follow-up questions about the same break are free - with
Stormglass that is 240 hours, every parameter and every model for one credit; with
keyless Open-Meteo it is 168 hours using two HTTP requests (marine + weather),
which reserve three conservative local quota units (marine 2, weather 1) against
the 10,000 calls/day upstream budget.

## Why not call the API directly

Stormglass returns seventeen parameters per hour, per model, in SI units and UTC,
with no notion of a break. This server does the interpretation once:

* **Break-relative judgement** - is the wind offshore for *this* beach, is the
  swell inside its window?
* **A single 0-10 score** with the factors behind it, so it can be explained or
  argued with.
* **A best window** and a per-day rollup, not 240 raw rows.
* **Local time and surf units** - "Saturday 06:00, 4 ft, 8 kn".
* **Confidence per hour** from model spread, at no extra cost.
* **Beach names without another service** - `find_spot` resolves "Mariscal,
  Bombinhas", `describe_spot` works out which way it faces.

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

Costs are Stormglass requests; with Open-Meteo a `surf_forecast` fetch uses 2 HTTP
requests, normally 3 local quota units (marine 2 + weather 1), and
`fetch_point_data`/`find_tide_stations` are unavailable. Forecast snapshots, tides,
sea level, astronomy and OSM lookups are cached on disk with stale fallback, and
identical concurrent misses share one upstream request. See
[docs/quota.md](docs/quota.md).

Typical flow: `list_spots` → `surf_forecast` → `tide_extremes` or `astronomy` when
time of day matters. For a new beach: `find_spot` → confirm → `describe_spot` →
`save_spot` → `surf_forecast`.

## Install

The server is published on [PyPI](https://pypi.org/project/surf-pal/). Run it with:

```sh
uvx surf-pal
```

Or install the command once:

```sh
uv tool install surf-pal
```

`uvx` and `uv` come from [uv](https://docs.astral.sh/uv/), and `uvx` caches the
package on first use. The server speaks MCP over stdio, so running it in a terminal
waits for a client instead of printing anything - that is expected.

Either bring a free [Stormglass](https://stormglass.io) key (10 requests/day), or
set `SURF_PAL_PROVIDER=openmeteo` to use keyless Open-Meteo (10,000 calls/day,
7-day forecast horizon).

To run from a clone instead (for development):

```sh
git clone https://github.com/matheusgalvao1/surf-pal
cd surf-pal
uv sync
cp .env.example .env      # paste your Stormglass key, or set SURF_PAL_PROVIDER=openmeteo
```

## Connect

The config just tells your client to run the command above. Add this:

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

Pin a version with `"args": ["surf-pal@0.1.0"]`. Client configs differ in key
names; the command, args and environment are what matter.

## Saving a break

Save a beach once and make it the default, then a bare `surf_forecast()` checks it
without coordinates. Ask your agent ("save my beach: Praia do Rosa, it faces
east") or edit `spots.json` yourself. See
[docs/setup.md](docs/setup.md#saved-spots).

## Use it as a skill

The repo also ships an agent skill in [`skills/surf-pal/`](skills/surf-pal/SKILL.md)
that teaches the workflow around the tools: resolve a beach before forecasting,
treat the facing direction as a proposal, notice stale data and quota, and answer
with a decision instead of a data dump.

Install it with the [GitHub CLI](https://cli.github.com):

```sh
gh skill install matheusgalvao1/surf-pal surf-pal --scope user
```

It asks which agent to install for; pass `--agent <name>` to skip the prompt.
`--scope user` installs everywhere, while the default `project` stays inside the
current repository. Pin a release with `surf-pal@v0.1.0`, and refresh later with
`gh skill update surf-pal`.

Without `gh`, copy `skills/surf-pal/` into your agent's skills directory. The
`references/` folder holds the deeper material: field-by-field interpretation, the
exact quota rules, and troubleshooting.

## Documentation

| Document | Contents |
| --- | --- |
| [docs/setup.md](docs/setup.md) | Install, client config, environment, spots, troubleshooting |
| [docs/tools.md](docs/tools.md) | Every tool: parameters, response fields, examples |
| [docs/scoring.md](docs/scoring.md) | How the 0-10 score, ratings and confidence work |
| [docs/quota.md](docs/quota.md) | Request economics, caching, staying inside 10/day |

## Contributing

See [AGENTS.md](AGENTS.md) for the layout, commands and the docs/skill sync
contract. In short: lint, format, test, and update the skill when behavior changes.

## Data and attribution

Forecast, tide and astronomy data come from [Stormglass](https://stormglass.io) or
[keyless Open-Meteo](https://open-meteo.com) depending on `SURF_PAL_PROVIDER`, and
are subject to their terms and attribution requirements (Open-Meteo data is CC BY
4.0; provide attribution when using it). Beach names, coordinates and coastline
geometry come from [OpenStreetMap](https://www.openstreetmap.org/copyright)
contributors, available under the ODbL; results shown by this server are derived
from that data, and any display of them should credit "© OpenStreetMap
contributors".

Code is MIT licensed (see [LICENSE](LICENSE)). `spots.json` is yours and is
git-ignored.
