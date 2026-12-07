# Quota

Stormglass's free tier allows **10 requests per day**, counted since 00:00 UTC.
That is plenty for a daily surf check because of how the API prices requests and
how this server spends them.

## What the API charges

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

## How the server spends it

1. `surf_forecast` fetches **240 hours** of all 17 surf parameters from **every
   model**, for one credit, even if you asked about one morning.
2. The raw response is stored on disk (`~/.cache/surf-pal`) as a snapshot per
   spot and source.
3. Every later call about that spot - another day, another window, hourly instead
   of 3-hourly - slices the snapshot locally: **0 credits**, milliseconds.
4. Snapshots are reused for **3 hours** (`SURF_PAL_SNAPSHOT_TTL`), then refreshed
   on the next call. Snapshots are pruned after 7 days.
5. If the quota is exhausted or the API fails, a snapshot up to **48 hours** old is
   served with `data.stale: true` and a note, instead of an error.
6. If the quota is exhausted and no snapshot covers the window, the tool returns a
   clear error without making a request.

Every forecast reply states its own cost:

```json
"data": {"age_minutes": 3, "cached": false, "stale": false,
         "requests_used": 1, "horizon_hours": 240}
```

`requests_used` is `0` when nothing was fetched.

## When a call costs a request

Only `surf_forecast` reads the snapshot. It answers from disk when **all four** of
these are true:

1. the same coordinates and `source` were fetched before (coordinates are compared
   to 4 decimal places, about 11 m),
2. that snapshot covers the requested window,
3. it was fetched less than 3 hours ago (`SURF_PAL_SNAPSHOT_TTL`),
4. `refresh` is not set.

Otherwise the call spends one credit. The 3 hours are measured from the **fetch**,
not from your last question, so asking every hour does not postpone the refresh.

| You ask | Cost |
| --- | --- |
| Another hour, day or interval inside the stored 240 h | 0 |
| The same spot after a 4-hour gap | 1 |
| A window past the snapshot's end (e.g. day 11) | 1 |
| The same place with a different `source` | 1 |
| A coordinate ~15 m away | 1 - it is a different file |
| `refresh=true` | 1 |

Everything else calls its own endpoint and is **not** served from the snapshot:
`tide_extremes`, `tide_sea_level`, `astronomy`, `get_elevation` and
`fetch_point_data` cost one request per call, however recent the spot's forecast
is. Identical repeats within 15 minutes are absorbed by the in-memory cache
(`SURF_PAL_CACHE_TTL`).

`refresh=true` cannot override an exhausted quota: with no credit left it falls
back to a snapshot up to 48 hours old (`data.stale: true`) or returns the quota
error. The 00:00 UTC quota reset and the 3-hour snapshot TTL are independent - a
new quota day does not make old data fresh.

## Budget arithmetic

| Habit | Requests/day |
| --- | --- |
| One spot, one morning check, follow-ups | 1 |
| Same spot morning and evening (snapshot older than 3 h) | 2 |
| One spot plus tide times | 2 |
| One spot plus tide plus sunrise | 3 |
| Three spots on a weekend | 3-4 |
| Ten different spots | 10 (no room for anything else) |

Each new break is a new snapshot, so it costs a request. Asking about the same
break again is free.

## Sensible defaults

* Leave `source` as `all`: same one credit, plus model spread and confidence.
* Ask for `interval_hours=1` only for the day you care about; use 3-6 for a
  multi-day view so the reply stays small.
* Leave `refresh` off unless you know the models have updated and you want the
  newest run.
* `find_tide_stations` and `check_api_key` are free; use them to sanity-check.
* The quota day starts at 00:00 UTC - 21:00 in UTC-3. A late-evening check counts
  against the next day's budget.

## Errors

| Response | Meaning |
| --- | --- |
| `402` | Daily quota exceeded; the server reports `used/limit` and suggests waiting for 00:00 UTC. |
| `403` | Invalid key. Run `check_api_key`. |
| `422` | The API rejected a parameter or coordinate; the detail is passed through. |
| `5xx` / timeout | One retry, then a stale snapshot if one exists, then an error. |

Requests that fail are not cached, so a failure does not silently poison later
answers.
