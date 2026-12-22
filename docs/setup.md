# Setup

## Requirements

* Python 3.11 or newer
* [uv](https://docs.astral.sh/uv/)
* One forecast provider:
  * **Stormglass** ([free tier](https://stormglass.io): 10 requests/day, all
    parameters, non-commercial), or
  * **Open-Meteo** (keyless, free non-commercial tier: 10,000 calls/day).

## Install

```sh
cd /path/to/surf-pal
uv sync
cp .env.example .env
```

Put the provider in `.env`:

```sh
# Stormglass (default)
STORMGLASS_API_KEY=your-key

# ...or keyless Open-Meteo instead
# SURF_PAL_PROVIDER=openmeteo
```

`.env` is git-ignored and loaded from the process working directory or the project
root. Real environment variables always win over `.env`.

Verify without spending a request:

```sh
uv run python -c "import surf_pal.server"   # tools import and register
uv run pytest -q                            # full suite, no network
```

Then call `check_api_key` from your client: with Stormglass it validates the key and
reports today's quota at zero cost; with Open-Meteo it confirms the endpoint is
reachable (no key is needed).

## Connect an MCP client

The server speaks MCP over **stdio**; it prints nothing to stdout except protocol
messages. Any client that can launch a local command works.

```json
{
  "mcpServers": {
    "surf-pal": {
      "command": "/Users/you/.local/bin/uv",
      "args": [
        "run",
        "--directory",
        "/Users/you/Developer/Personal/surf-pal",
        "surf-pal"
      ],
      "env": {
        "STORMGLASS_API_KEY": "your-key",
        "SURF_PAL_TIMEZONE": "America/Sao_Paulo",
        "SURF_PAL_UNITS": "surf"
      }
    }
  }
}
```

Notes:

* **Use an absolute path to `uv`.** Most clients do not source your shell profile,
  so `uv` on `PATH` may not resolve. `which uv` gives the path.
* If your client names the server `surf-pal`, tools usually appear as
  `surf_pal_surf_forecast` or similar; some clients prefix, some don't.
* Omit `STORMGLASS_API_KEY` from `env` if you prefer the project `.env`, or set
  `"SURF_PAL_PROVIDER": "openmeteo"` to run keyless with Open-Meteo.
* To debug interactively, the MCP Inspector works with the same command:
  `npx @modelcontextprotocol/inspector uv run --directory /path/to/surf-pal surf-pal`.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `SURF_PAL_PROVIDER` | `stormglass` | Forecast provider: `stormglass` or `openmeteo`. |
| `STORMGLASS_API_KEY` | - | Required when the provider is `stormglass`; ignored by Open-Meteo. |
| `SURF_PAL_TIMEZONE` | `UTC` | Fallback IANA zone when a spot's coordinates cannot be resolved to one; explicit per-call `timezone` still wins. |
| `SURF_PAL_UNITS` | `metric` | `metric` (m, m/s, °C), `imperial` (ft, mph, °F), `surf` (ft, kn, °C). |
| `SURF_PAL_SOURCE` | `all` | Model selection. Stormglass: `all` (plus spread), `sg`, or `sg,ecmwf`. Open-Meteo: `all` (`best_match`) or one marine model id such as `ecmwf_wam`. |
| `SURF_PAL_DEFAULT_SPOT` | none | Legacy default spot key/alias used when a tool is called without coordinates and no `profile_id` is supplied. |
| `SURF_PAL_SPOTS_FILE` | see below | Legacy saved spot list path (used when no `profile_id` is supplied). |
| `SURF_PAL_PROFILES_DIR` | none | Root directory for per-profile spots: `<dir>/<profile_id>/spots.json`. Required when a tool call includes `profile_id`. |
| `SURF_PAL_GEOCODER_URL` | `https://nominatim.openstreetmap.org` | Nominatim-compatible geocoder for `find_spot`/`describe_spot`. Keyless. |
| `SURF_PAL_CONTACT_EMAIL` | none | Optional contact appended to the OSM User-Agent. |
| `SURF_PAL_DISABLE_GEOCODER` | off | `1` makes name lookup and coastline derivation fully offline. |
| `SURF_PAL_CACHE_DIR` | `~/.cache/surf-pal` | Forecast snapshots, namespaced resource/OSM caches (pruned/evicted), and the persistent Open-Meteo budget file. |
| `SURF_PAL_SNAPSHOT_TTL` | `3` | Hours a forecast snapshot is reused, measured from the fetch, before a call refreshes it. |
| `SURF_PAL_CACHE_TTL` | `900` | Seconds identical HTTP responses are reused in memory (also bounded per provider client). |
| `SURF_PAL_ALLOW_REFRESH` | `1` | Set `0` to ignore tool/user `refresh=true`; the call uses normal cache lookup instead (useful for public bots). |
| `SURF_PAL_DAILY_CALL_BUDGET` | `9000` | Persistent UTC-day outbound Open-Meteo quota-unit budget, including retries; `0` disables. Marine requests reserve 2 units (12 variables), weather 1; ~9000 stays safely under the 10,000/day free limit. |
| `STORMGLASS_BASE_URL` | `https://api.stormglass.io/v2` | Override for tests or a proxy. |

Every tool also accepts `units` and `timezone` per call, which override the
defaults.

## API keys and providers

**Select one provider with `SURF_PAL_PROVIDER`. Stormglass needs a key; Open-Meteo
is keyless.**

| Provider | Used for | Key? | Free limits | Horizon |
| --- | --- | --- | --- | --- |
| Stormglass (default) | Forecasts, station tides, astronomy, elevation, raw point data | **Yes** - free tier, 10 requests/day | 10/day, non-commercial | 15 days (360 h) |
| Open-Meteo | Forecasts, modelled sea level, derived tide extremes, sunrise/sunset, elevation | No | 10,000 calls/day, 300k/month, non-commercial | 7 days (168 h) |
| Nominatim (OpenStreetMap) | `find_spot`, `describe_spot` name lookup | No | fair use | - |
| Overpass / OSM map API | `describe_spot` coastline geometry | No | fair use | - |

Open-Meteo is the generous, no-key option: one `surf_forecast` fetch uses two
calls (marine and weather), but 10,000 calls/day leaves plenty of room. It has no
tide-station endpoints (`find_tide_stations`), no raw point passthrough
(`fetch_point_data`), no moon phases, and its `tide_extremes` are derived from the
modelled `sea_level_height_msl` series (`basis: "derived"`) - approximate near
coasts. Stormglass remains the full-featured provider and the default.

Stormglass keys are personal and per-request: the free tier meters *your* key, so
each user brings their own. Quota is shared with any other app using the same key,
and one `surf_forecast` call costs one request however many parameters or hours it
asks for (see [quota.md](quota.md)). Open-Meteo requires no key, so it is easy to
share; use its customer endpoint or self-host for commercial use.

The OpenStreetMap services have no account, but their fair-use policy asks for an
identifying User-Agent, at most about one request per second, caching, and no bulk
downloads. The server does all of that: it sends `surf-pal/<version>` (optionally
with `SURF_PAL_CONTACT_EMAIL`), throttles to one call per second process-wide, and
caches results for a day on disk. OSM search cache keys are hashed and raw search
phrases are not written into cache metadata. A lookup only happens for a beach
that is not already in your spot file, so normal use is a handful of requests in
total.

Set `SURF_PAL_DISABLE_GEOCODER=1` to remove third-party lookups entirely: saved
spots still resolve, and tools still accept `lat`/`lng`.

## Saved spots

A spot name unlocks break-relative judgement: offshore wind, swell alignment and a
sensible ideal size. Without it you still get waves, periods, directions and a
wind-speed-based score.

### Per-profile storage for hosted bots

Every MCP tool accepts an optional internal `profile_id` string (numeric, 1-20
digits — e.g. a Telegram user id). Hosts inject it outside model control so each
user's spots and default break stay isolated:

* With `profile_id`: spots are read and written at
  `<SURF_PAL_PROFILES_DIR>/<profile_id>/spots.json`.
* Without `profile_id`: legacy behavior is unchanged
  (`SURF_PAL_SPOTS_FILE`, `~/.config/surf-pal/spots.json`, then `./spots.json`).
* A profile uses only its own file default; `SURF_PAL_DEFAULT_SPOT` and other
  profiles never leak into it.
* Invalid ids and path traversal attempts are rejected with a clear error.

Timezones are inferred offline from the resolved spot or coordinate using a
land-only IANA lookup, so `America/Sao_Paulo` for Bombinhas and `Europe/Lisbon`
for Lisbon. Open-water coordinates with no land zone fall back to
`SURF_PAL_TIMEZONE` (default `UTC`) instead of synthetic ocean zones. Relative
windows such as `today`/`tomorrow` are read in that zone. Minute/hour offsets add
in UTC; day/week offsets and `today`/`tomorrow` use local calendar days across
DST. Naive local timestamps in a DST gap or fall-back overlap require an explicit
UTC offset (or `Z`). An explicit `timezone` argument always wins.

```sh
cp spots.example.json spots.json
```

```json
{
  "default": "itacoatiara",
  "spots": {
    "itacoatiara": {
      "name": "Itacoatiara",
      "aliases": ["ita"],
      "lat": -22.9736,
      "lng": -43.0333,
      "facing_degrees": 170,
      "offshore_wind_from": 350,
      "ideal_swell_height_m": [1.0, 2.0],
      "ideal_swell_period_s": [9, 15],
      "notes": "Beach break with lefts and rights."
    }
  }
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `lat`, `lng` | yes | Break coordinates. |
| `name` | no | Display name (defaults to the key). |
| `aliases` | no | Extra names the agent can use. |
| `facing_degrees` | no | Direction the break looks at; waves arrive *from* about this bearing. |
| `offshore_wind_from` | no | Direction the wind should come *from*. Defaults to `facing_degrees + 180`. |
| `ideal_swell_height_m` | no | `[min, max]` metres; full score inside, default `[0.8, 2.5]`. |
| `ideal_swell_period_s` | no | `[min, max]` seconds; default `[8, 14]`. |
| `notes` | no | Free text passed back to the agent. |

Lookup order: `SURF_PAL_SPOTS_FILE`, then `~/.config/surf-pal/spots.json`, then
`./spots.json`. The example coordinates are approximate - check them on a map.
`facing_degrees` only needs to be roughly right; the classifier uses 45°/90°/135°
bands.

### Finding a beach by name

You can say "surf at Mariscal, Bombinhas" without knowing the coordinates. The
agent runs `find_spot` → `describe_spot` → `save_spot`:

1. `find_spot` matches your saved spots first, then a keyless OSM geocoder.
2. You pick the right candidate. The server never picks silently.
3. `describe_spot` proposes the name, facing direction and offshore wind from OSM
   coastline geometry, with a confidence.
4. `save_spot` stores the confirmed facts, so the lookup never runs again.

A name that cannot be found returns `found: false`, and the agent is told to ask
for a nearby town - not to guess coordinates.

### Making one spot the default

You don't have to edit anything: the agent can do it for you.

1. "Save my beach: Praia do Rosa, it faces east." → the agent calls `save_spot`
   with the coordinates, orientation and your size preference.
2. The first saved spot becomes the default automatically. For later ones, ask
   "make Rosa my default" → `set_default_spot`.

That writes `"default": "praia-do-rosa"` at the top level of `spots.json`. From
then on, a tool call with no location at all uses that break:

* `surf_forecast()` - the daily "how's the surf?" question
* `tide_extremes()`, `tide_sea_level()`, `astronomy()`, `get_elevation()`,
  `find_tide_stations()` and `fetch_point_data()` - all use its coordinates

An explicit `spot` or `lat`/`lng` still wins, so you can ask about another break
any time.

The environment variable `SURF_PAL_DEFAULT_SPOT` is an override for scripts and
per-client setups; when set, it wins over the file. `list_spots` reports both
`default` and `default_source`, so it is always clear which one is in effect. If a
default names a spot that doesn't exist, the error says so explicitly instead of
silently guessing.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `STORMGLASS_API_KEY is not set` | Provider is `stormglass` but the key is missing from `env` and `.env`; set the key or use `SURF_PAL_PROVIDER=openmeteo`. |
| `Stormglass rejected the API key (HTTP 403)` | Key is wrong or has been rotated. Run `check_api_key`. |
| `daily quota exhausted (10/10)` | Ten successful Stormglass requests since 00:00 UTC. Wait for the reset (21:00 in UTC-3) or use a cached snapshot. |
| `Open-Meteo rate limit exceeded (HTTP 429)` | Too many Open-Meteo calls too quickly; wait and retry. |
| `Unknown provider 'x'` | Set `SURF_PAL_PROVIDER` to `stormglass` or `openmeteo`. |
| `... does not support tide stations` (or `raw point data`) | That tool is Stormglass-only; switch providers or use another tool. |
| `Invalid profile_id` | Host supplied a non-numeric or malformed id; expected 1-20 digits. |
| `SURF_PAL_PROFILES_DIR is not set` | A tool was called with `profile_id`; configure the profiles root directory. |
| `Default spot 'x' for this profile does not exist` | The profile's own `spots.json` default points at a missing key; fix or unset it. |
| `Stormglass could not process the request` | A parameter name or coordinate the API rejects; the 422 detail is included. |
| `No forecast hours matched...` | The window/interval combination filtered everything out; widen the window or use `interval_hours=1`. |
| `SURF_PAL_DEFAULT_SPOT is set to 'x', but no such spot exists` | The variable doesn't match a spot key or alias. Fix the name or unset it. |
| Times look shifted | Naive input is read in the tool's `timezone`. Pass `timezone`, or send `Z`/offset for absolute UTC. |
| Client says the server failed to start | Use the absolute path to `uv`, and make sure `uv sync` has run in the project. |
