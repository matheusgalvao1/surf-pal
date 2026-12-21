# Quota

Costs depend on the configured provider (`SURF_PAL_PROVIDER`).

| Provider | Free tier (upstream) | Forecast fetch | Horizon |
| --- | --- | --- | --- |
| Stormglass (default) | **10 requests/day**, key required, non-commercial | 1 HTTP request = 1 credit | 15 days (360 h) |
| Open-Meteo | **10,000 calls/day** (300k/month), keyless, non-commercial | 2 HTTP requests; normally **3 local quota units** (marine 2 + weather 1) | 7 days (168 h) |

Both cache snapshots on disk, so follow-up questions about the same break are
free. The rest of the Stormglass numbers below explain why 10/day goes a long way;
Open-Meteo swaps the quota math for a much larger call budget and a shorter horizon.
Open-Meteo's upstream variable-weighted call accounting is separate from Surf Pal's
conservative local quota units; both are described below.

## Stormglass costs

Stormglass's free tier allows **10 requests per day**, counted since 00:00 UTC.

| Fact | Value |
| --- | --- |
| Cost of a point request | **1 credit**, regardless of how many parameters or hours |
| Parameters per request | Any combination, all in one request |
| Horizon | up to 360 hours (15 days) |
| Models per request | Several, when `source` is omitted (measured: 6) |
| Payload for 240 h × 11 params × 6 models | ~150-250 KB, ~1.6 s |
| Tide station list | `cost: 0` |
| Bulk coordinates | Not available - one point per request |

Because the price does not depend on the window, fetching **wide** is free.

### Open-Meteo costs

Open-Meteo is keyless and returns marine and weather data from two endpoints, so a
normal `surf_forecast` fetch makes **2 HTTP requests** (marine + weather). Upstream
Open-Meteo counts API calls with fractional weighting when a request has more than
10 variables or spans more than two weeks; the marine request asks 12 variables
(about 1.2 upstream calls) and the 6-variable weather request about 1, so the
upstream total is roughly 2.2 calls for that fetch.

Surf Pal's local budget charges conservative whole **quota units** instead: marine
12 variables reserves **2 units**, weather reserves **1**, and a normal forecast
reserves **3 local units**. Retries reserve the same request's units again.
`SURF_PAL_DAILY_CALL_BUDGET` defaults to **9000 local units** and persists in
`<SURF_PAL_CACHE_DIR>/openmeteo_budget.sqlite3`, leaving margin under the upstream
10,000 calls/day limit. `tide_extremes`, `tide_sea_level`, `astronomy` and
`get_elevation` are one HTTP request and normally one local unit each (long date
spans may reserve more). `find_tide_stations` and `fetch_point_data` are
Stormglass-only and return a clear unsupported error. Open-Meteo does not return a
daily quota block (`quota: null`); `check_api_key` is a free reachability check.

## How the server spends it

1. `surf_forecast` fetches **240 hours** of all 17 surf parameters from **every
   model**, for one credit, even if you asked about one morning. With Open-Meteo it
   fetches the provider's 168-hour horizon using two HTTP requests (three local
   quota units).
2. The normalised response is stored on disk (`~/.cache/surf-pal`) as a snapshot per
   spot, provider and source.
3. Every later call about that spot - another day, another window, hourly instead
   of 3-hourly - slices the snapshot locally: **0 calls**, milliseconds.
4. Snapshots are reused for **3 hours** (`SURF_PAL_SNAPSHOT_TTL`), then refreshed
   on the next call. Snapshots are pruned after 7 days.
5. If the API fails (or Stormglass's quota is exhausted), a snapshot up to **48
   hours** old is served with `data.stale: true` and a note, instead of an error.
6. If the quota is exhausted (Stormglass) and no snapshot covers the window, the
   tool returns a clear error without making a request.

Every forecast reply states its own cost:

```json
"data": {"age_minutes": 3, "cached": false, "stale": false,
         "requests_used": 1, "horizon_hours": 240}
```

`requests_used` is `0` when nothing was fetched, `1` for a Stormglass fetch, and
`2` for an Open-Meteo forecast fetch (HTTP requests; the local Open-Meteo budget
reserves 3 units for that fetch).

## Other disk caches

Beyond forecast snapshots, similar data is cached in its own namespace under
`SURF_PAL_CACHE_DIR` (separate subdirectories):

| Data | Key includes | Fresh TTL | Stale fallback |
| --- | --- | --- | --- |
| `tide_extremes` | provider, coords, window, datum | 3 h | 48 h |
| `tide_sea_level` | provider, coords, window, datum | 3 h | 48 h |
| `astronomy` | provider, coords, window, output timezone | 24 h | 7 days |
| `find_spot` / `describe_spot` (OSM) | normalized query or coords, limit/radius | 24 h | 7 days |

`get_elevation` and `fetch_point_data` are not cached beyond the in-memory HTTP
cache. If a provider call fails or the provider is in a rate-limit cooldown, a
cached tide/sea-level/astronomy/geocode entry inside its stale window is served
instead of failing. Entries are written atomically.

Concurrent identical misses are coalesced per normalized cache key (provider,
rounded coordinates to 4 decimals, window/source/datum/timezone as relevant), so
two simultaneous calls share one upstream request instead of stampeding the API.
Coordinates are rounded to 4 decimals (~11 m), matching forecast snapshots.

Open-Meteo transient failures use bounded backoff with up to three attempts and
honor `Retry-After` when it fits the bound; a 429 or repeated 5xx opens a short
cooldown so bursts do not hammer the API. A larger `Retry-After` skips the sleep
and opens the cooldown immediately, falling back to stale cache if available. The
cooldown records the deadline even while a retry is in flight, only one recovery
probe is admitted after it expires, older in-flight responses cannot clear a newer
cooldown, and quota cooldowns are never shortened by transient failures.
Stormglass requests keep their single retry behavior.

Disk namespaces expire entries after their stale horizon and enforce entry/byte
caps; the OSM in-memory cache is bounded too, and cache filesystem failures are
treated as best-effort misses so a broken cache directory never breaks a fetch.

## Persistent Open-Meteo call budget

`SURF_PAL_DAILY_CALL_BUDGET` (default **9000**; set `0` to disable) caps outbound
Open-Meteo quota units per UTC day at the transport boundary. Every outbound
attempt is reserved transactionally in SQLite before it is sent, including
retries. Units are conservative: a request with more than 10 variables or a date
span over two weeks costs more than 1 (for example the 12-variable marine forecast
reserves 2 units, weather reserves 1). The count persists in
`<SURF_PAL_CACHE_DIR>/openmeteo_budget.sqlite3` across processes/restarts and
resets at 00:00 UTC. If reservation cannot be persisted, an uncached request is
rejected rather than bypassing the budget; cached snapshots, resource caches and
geocode hits remain usable even when exhausted. Automatic HTTP redirects are
disabled so they cannot add uncounted upstream calls.

## When a call costs a request

Only `surf_forecast` reads the forecast snapshot. It answers from disk when
**all four** of these are true:

1. the same coordinates and `source` were fetched before (coordinates are compared
   to 4 decimal places, about 11 m),
2. that snapshot covers the requested window,
3. it was fetched less than 3 hours ago (`SURF_PAL_SNAPSHOT_TTL`),
4. `refresh` is not set (or is disabled by `SURF_PAL_ALLOW_REFRESH=0`).

Otherwise the call fetches: 1 Stormglass credit, or 2 Open-Meteo HTTP requests
(which reserve 3 local quota units: marine 2 + weather 1). The 3 hours are measured
from the **fetch**, not from your last question, so asking every hour does not
postpone the refresh.

| You ask | Cost (Stormglass credits / Open-Meteo HTTP requests) |
| --- | --- |
| Another hour, day or interval inside the stored horizon | 0 / 0 |
| The same spot after a 4-hour gap | 1 / 2 |
| A window past the snapshot's end (e.g. day 11) | 1 / 2 |
| The same place with a different `source` | 1 / 2 |
| A coordinate ~15 m away | 1 / 2 - it is a different file |
| `refresh=true` | 1 / 2 (0 if the host disabled refresh) |

Open-Meteo cells in this table count HTTP requests; every Open-Meteo forecast fetch
reserves 3 local quota units (marine 2 + weather 1) from the daily budget.

`tide_extremes`, `tide_sea_level`, `astronomy` and `get_elevation` cost one
request on a cache miss, however recent the forecast snapshot is; the first three
are served from their own disk caches within the TTL above (Stormglass and
Open-Meteo both support them; `get_elevation` is uncached). `fetch_point_data` is
uncached and Stormglass-only. OSM lookups are cached both in memory
(`SURF_PAL_CACHE_TTL`) and on disk; Nominatim/Overpass requests remain paced to at
most one per second globally, and cached hits never touch that throttle.

`refresh=true` cannot override an exhausted quota: with no credit left it falls
back to a snapshot up to 48 hours old (`data.stale: true`) or returns the quota
error. Hosts can set `SURF_PAL_ALLOW_REFRESH=0` (default `1`): then `refresh=true`
is ignored and behaves as a normal cache lookup, fetching only when no fresh
snapshot covers the window. The 00:00 UTC quota reset and the 3-hour snapshot TTL
are independent - a new quota day does not make old data fresh.

## Budget arithmetic (Stormglass)

| Habit | Requests/day |
| --- | --- |
| One spot, one morning check, follow-ups | 1 |
| Same spot morning and evening (snapshot older than 3 h) | 2 |
| One spot plus tide times | 2 |
| One spot plus tide plus sunrise | 3 |
| Three spots on a weekend | 3-4 |
| Ten different spots | 10 (no room for anything else) |

Each new break is a new snapshot, so it costs a request. Asking about the same
break again is free. With Open-Meteo the same habits fit comfortably inside
10,000 calls/day.

## Sensible defaults

* Leave `source` as `all`: Stormglass returns every model with spread and
  confidence for one credit; Open-Meteo uses `best_match`.
* Ask for `interval_hours=1` only for the day you care about; use 3-6 for a
  multi-day view so the reply stays small.
* Leave `refresh` off unless you know the models have updated and you want the
  newest run.
* `find_tide_stations` and `check_api_key` are free on Stormglass; `check_api_key`
  is also free on Open-Meteo.
* The Stormglass quota day starts at 00:00 UTC - 21:00 in UTC-3. A late-evening
  check counts against the next day's budget.

## Errors

| Response | Meaning |
| --- | --- |
| `402` | Stormglass daily quota exceeded; the server reports `used/limit` and suggests waiting for 00:00 UTC. |
| `403` | Invalid Stormglass key. Run `check_api_key`. |
| `422` | The API rejected a parameter or coordinate; the detail is passed through. |
| `429` | Open-Meteo rate limit: bounded retries honor `Retry-After`, then a short cooldown; serve stale cache if available, then report the wait. |
| `5xx` / timeout | Bounded retry, then a stale snapshot/cache if one exists, then an error. |
| `Open-Meteo daily call budget exhausted` | The persistent `SURF_PAL_DAILY_CALL_BUDGET` (default 9000 calls/UTC day) is used up; cached results still work. Wait for 00:00 UTC or raise/disable the host budget. |

Requests that fail are not cached, so a failure does not silently poison later
answers.
