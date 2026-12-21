# Tools

Thirteen tools, all over MCP. Cost is in forecast-provider requests (Stormglass by
default; set `SURF_PAL_PROVIDER=openmeteo` for keyless Open-Meteo); identical
responses are also cached in memory, and `surf_forecast` reads an on-disk snapshot
when one covers the window (see [quota.md](quota.md)).

## Conventions

* **Directions are "from".** `direction_deg: 160` means the swell comes from the
  south-southeast, which is what `facing_degrees` is compared against.
* **Times** are ISO-8601. Every row has UTC `time` and local `time_local`, plus a
  short `label` (`Mon 07 Dec 08:00`). Naive input is read in the tool's
  `timezone`.
* **Units** follow the `units` argument: `metric` (m, m/s, °C), `imperial` (ft,
  mph, °F) or `surf` (ft, kn, °C). Each reply states its units.
* **Quota** appears as `quota: {daily, used, remaining}` from Stormglass's `meta`,
  or `quota: null` when that provider does not report a daily quota (Open-Meteo)
  or the call answered from cache.
* **Timezone** defaults to the resolved spot's IANA land zone (open-water points
  fall back to `SURF_PAL_TIMEZONE`, then `UTC`). Relative words (`today`,
  `tomorrow`) and naive timestamps use that zone; an explicit `timezone` argument
  still wins. `+Nm`/`+Nh` offsets add in UTC, while `+Nd`/`+Nw` advance local
  calendar days across DST. Naive local times in a DST gap or overlap require an
  explicit UTC offset (or `Z`).
* **Profiles** every tool accepts an optional internal `profile_id` (numeric
  string, 1-20 digits). When supplied, spots live under
  `<SURF_PAL_PROFILES_DIR>/<profile_id>/spots.json` and stay isolated from other
  profiles. Hosts inject it; leave it unset for legacy single-user storage.
* **Location is optional.** Omit `spot` and `lat`/`lng` and the server uses the
  profile's default spot (or `SURF_PAL_DEFAULT_SPOT` in legacy mode); if that isn't
  configured, it asks for coordinates.
* **Caching.** Forecast snapshots, tides, sea level, astronomy and OSM geocoding
  results persist on disk under `SURF_PAL_CACHE_DIR`; identical concurrent misses
  share one upstream request. See [quota.md](quota.md#other-disk-caches).

---

## surf_forecast

```
surf_forecast(spot?, lat?, lng?, start?, end?, hours=120, interval_hours=3,
              source="all", refresh=false, units?, timezone?)
```

The main tool. Give a saved `spot` (preferred) or `lat`/`lng`. Costs nothing when a
snapshot less than 3 hours old covers the window, otherwise a fetch (1 Stormglass
request or 2 Open-Meteo calls); see
[quota.md](quota.md#when-a-call-costs-a-request) for the exact rule.

| Parameter | Notes |
| --- | --- |
| `spot` | Name or alias from `list_spots`. Mutually exclusive with `lat`/`lng`. |
| `lat`, `lng` | Decimal degrees. |
| `start`, `end` | ISO-8601, `now`, `today`, `tomorrow`, or `+36h`. Default: now. |
| `hours` | Window length when `end` is omitted. Default 120, max 360 (15 days) on Stormglass or 168 (7 days) on Open-Meteo. |
| `interval_hours` | Sampling step for returned rows. Default 3, use 1 for a session. |
| `source` | Model selection. Stormglass: `all` (default, every model plus spread), `sg`, or `sg,ecmwf`. Open-Meteo: `all` (`best_match`) or one marine model id such as `ecmwf_wam`. |
| `refresh` | Force a new request even when a recent snapshot exists. Still limited by quota. Hosts can set `SURF_PAL_ALLOW_REFRESH=0` so `refresh=true` is ignored (normal cache lookup). Default false. |
| `units`, `timezone` | Per-call overrides. |

Returns:

```json
{
  "spot": {"name": "Itacoatiara", "lat": -22.9736, "lng": -43.0333,
           "facing_degrees": 170, "offshore_wind_from": 350},
  "generated_at": "2026-12-07T08:00-03:00",
  "window": {"start_local": "2026-12-07T08:00-03:00", "end_local": "2026-12-12T08:00-03:00",
             "start_utc": "2026-12-07T11:00:00+00:00", "end_utc": "...", "interval_hours": 3},
  "timezone": "America/Sao_Paulo",
  "units": {"height": "ft", "speed": "kn", "temperature": "°C", "wave_period": "s",
            "direction": "degrees, direction the wind/waves come from (0=N)"},
  "source": "all",
  "primary_model": "sg",
  "models": ["dwd", "ecmwf", "ecmwf:aifs", "meto", "noaa", "sg"],
  "data": {"fetched_at_local": "2026-12-07T08:27-03:00", "age_minutes": 3,
           "cached": false, "stale": false, "requests_used": 1, "horizon_hours": 240},
  "quota": {"daily": 10, "used": 9, "remaining": 1},
  "summary": {
    "best_window": {"label": "Mon 07 Dec 20:00 - Tue 08 Dec 02:00",
                    "start_local": "...", "end_local": "...",
                    "mean_score": 9.6, "rating": "epic",
                    "samples": 2, "span_hours": 6.0},
    "days": [
      {"date": "2026-12-07", "day": "Mon 07 Dec",
       "wave_height_min": 5.3, "wave_height_max": 7.2,
       "dominant_swell": {"degrees": 177, "compass": "S"},
       "wind_speed_max": 5.1, "dominant_wind": "offshore",
       "best_time_local": "Mon 07 Dec 23:00",
       "best_score": 8.6, "best_rating": "epic"}
    ]
  },
  "hours": [
    {"time": "2026-12-07T11:00:00+00:00", "time_local": "2026-12-07T08:00-03:00",
     "label": "Mon 07 Dec 08:00",
     "wave": {"height": 7.2, "period_s": 8.6, "direction_deg": 168, "direction": "SSE"},
     "swell": {"height": 6.5, "period_s": 11.9, "direction_deg": 177, "direction": "S"},
     "secondary_swell": {"height": 2.2, "period_s": 6.2, "direction_deg": 102, "direction": "ESE"},
     "wind": {"speed": 2.9, "gust": 7.0, "direction_deg": 25, "direction": "NNE",
              "relation": "offshore"},
     "water_temperature": 21.1, "air_temperature": 20.6,
     "cloud_cover": 100, "precipitation": 1.11, "sea_level": -0.1,
     "swell_alignment": "aligned", "score": 9.6, "rating": "epic",
     "confidence": "medium",
     "model_spread": {"wave_height": [4.9, 7.2], "swell_period": [11.9, 14.2],
                      "wind_speed": [2.9, 5.8]},
     "factors": ["offshore 2.9 kn", "gusty", "swell lines up with the break"]}
  ]
}
```

`data.requests_used` is the honest cost of the call: `1` for a Stormglass fetch,
`2` for an Open-Meteo fetch, `0` when it answered from a snapshot. `data.stale`
marks a snapshot reused after the API failed or the quota ran out. On Open-Meteo
`models` is a single entry and `model_spread`/`confidence` are absent. See
[scoring.md](scoring.md) for `score`, `rating`, `confidence`, `model_spread` and
`factors`.

---

## tide_extremes

```
tide_extremes(lat, lng, start?, end?, hours=48, datum="MSL", units?, timezone?)
```

High and low tides. On Stormglass they come from the nearest station
(`basis: "api"`). On Open-Meteo they are derived from modelled
`sea_level_height_msl` (`basis: "derived"`, `station: null`) and are approximate
near coasts. Cached on disk for 3 h fresh / 48 h stale fallback; one request on a
cache miss.

Returns `extremes` (`time`, `time_local`, `label`, `type` of `high`/`low`,
`height`), `station` (`name`, `distance_km`, …, or `null`), `datum`, `units`,
`data` (`fetched_at_local`, `age_minutes`, `cached`, `stale`), plus a `caveat` when
the station is more than 40 km away.

Tip: `datum` accepts `LAT`, `MLLW`, `MLW`, `MSL`, `MHW`, `MHHW`, `HAT` on
Stormglass; Open-Meteo supports `MSL` only.

---

## tide_sea_level

```
tide_sea_level(lat, lng, start?, end?, hours=24, datum="MSL",
               interval_hours=1, units?, timezone?)
```

Hourly sea level. Returns `sea_level` rows with `height` and `trend`
(`rising`/`falling`/`steady` versus the previous returned row), plus `station`
(`null` on Open-Meteo), `datum`, `units`, `basis`, and `data`
(`fetched_at_local`, `age_minutes`, `cached`, `stale`). Cached 3 h fresh / 48 h
stale fallback; one request on a cache miss. Open-Meteo uses modelled sea level
referenced to `MSL`, so that is the only supported datum.

---

## astronomy

```
astronomy(lat, lng, start?, days=3, timezone?)
```

Sunrise, sunset, civil/nautical/astronomical dawn and dusk, daylight hours, and
moonrise/moonset/illumination/phase per day. Returns exactly `days` local calendar
dates starting from the start date's local date in the effective output timezone;
sunrise and sunset are assigned by their own date in that timezone. Cached 24 h
fresh / 7-day stale fallback; one request on a cache miss. Open-Meteo supplies
sunrise/sunset only; the dawn fields and moon fields are `null` there. Returns
`days`, `timezone`, `data` (`fetched_at_local`, `age_minutes`, `cached`, `stale`)
and `quota`.

---

## fetch_point_data

```
fetch_point_data(lat, lng, endpoint="weather", params?, start?, end?,
                 hours=24, interval_hours=1, source?, timezone?)
```

Raw Stormglass values for parameters the surf tools don't cover - currents,
visibility, salinity, chlorophyll, UV, historical reanalysis. **Stormglass only**:
Open-Meteo returns a readable unsupported error.

* `endpoint`: `weather`, `bio`, `solar`, `historical` or `elevation`.
* `params`: list of Stormglass parameter names, required except for `elevation`.
* `historical` needs a `start` at least a week in the past and returns at most 10
  days per request.
* `elevation` ignores the window and params; it answers the coordinate.

Values are returned as sent, with a `{model: value}` map per parameter, so
different models can be compared. SI units. One request.

---

## find_tide_stations

```
find_tide_stations(lat, lng, radius_km=150, limit=10)
```

Tide stations within a radius, closest first, with `distance_km`. Useful to judge
how much to trust `tide_extremes`. No quota cost. **Stormglass only**: Open-Meteo
returns a readable unsupported error (there are no station-based tides).

---

## get_elevation

```
get_elevation(lat, lng, units?)
```

Seabed or land elevation at the coordinate (`negative` means depth). Handy for
reef and sandbank breaks. One request. Stormglass reports GEBCO bathymetry;
Open-Meteo reports Copernicus DEM GLO-90 terrain elevation.

---

## find_spot

```
find_spot(query, limit=5)
```

Turns a beach name into coordinates. Saved spots are matched first, offline; only
on a miss does it ask the keyless OpenStreetMap geocoder (Nominatim). Results are
ranked so exact names and `natural=beach` features come before towns, streets and
administrative areas.

Returns `found`, `source` (`spots.json` or `nominatim`), `candidates` (name,
`lat`, `lng`, `kind`, `region`, and `saved_as` when already saved) and a `next`
hint. `found: false` with an empty list means *not found* - the correct response
is to ask for a town or country, never to invent coordinates. No quota cost.

---

## describe_spot

```
describe_spot(lat, lng, name?, include_elevation=false, units?)
```

The reverse direction: given coordinates, proposes what is known about the place.
It reverse-geocodes the nearby natural feature (`layer=natural`, so a street name
does not win), then derives which way the break faces from OSM coastline geometry.

The facing estimate weights coastline segments by length and proximity, because a
bay that curves away would otherwise blur the direction. It always carries a
confidence and its evidence (`segments`, `span_km`, `nearest_km`,
`spread_degrees`); treat it as a proposal to confirm with a local.

Pass `name` when the user already confirmed one from `find_spot`; it is kept in
the proposal even if OSM names the nearest feature differently. An inland point
gets an explicit note about its distance from the coastline.

Returns `nearby`, `orientation`, a `proposal` object ready to pass to `save_spot`,
`elevation` when asked, `sources`, `notes` and `quota`. Costs no forecast quota
unless `include_elevation` is true (then 1 request).

**OSM is not a required service.** Lookup needs no key, sends an identifying
User-Agent and caches results; `SURF_PAL_DISABLE_GEOCODER=1` turns every network
lookup off. Overpass is tried first for coastline geometry, with the OSM map API
as a fallback.

---

## list_spots

```
list_spots()
```

Saved breaks from `spots.json`, including facing direction, offshore direction,
ideal ranges and notes, plus `file`, `default` and `default_source`. No quota
cost. If nothing is saved it returns a hint; if spots exist but no default is set,
it says so too.

---

## save_spot

```
save_spot(name, lat, lng, facing_degrees?, offshore_wind_from?,
          ideal_swell_height_m?, ideal_swell_period_s?,
          aliases?, notes?, make_default=false)
```

Writes a break to the spot file so it can be used by name. Re-saving the same name
updates it. The **first** spot saved becomes the default automatically, so
afterwards a bare `surf_forecast()` checks it.

| Parameter | Notes |
| --- | --- |
| `name` | As people say it; becomes the key (`praia-do-rosa`). |
| `lat`, `lng` | Decimal degrees. |
| `facing_degrees` | Direction the beach looks at, where waves arrive from: south = 180. |
| `offshore_wind_from` | Direction of the clean wind; defaults to facing + 180. |
| `ideal_swell_height_m` | `[min, max]` metres for full marks. |
| `ideal_swell_period_s` | `[min, max]` seconds. |
| `aliases` | Other names the user may say. |
| `notes` | Free text kept with the spot. |
| `make_default` | Also make it the default. |

Returns `saved`, `key`, `spot`, `default`, `default_source`, `file` and the list of
`saved` spots. No quota cost.

**Ask for the orientation.** `facing_degrees` is what enables the offshore-wind
and swell-alignment judgement; anything roughly right works, because the
classifier uses wide bands. If you only have coordinates, run `describe_spot`
first and pass its `proposal` here.

---

## set_default_spot

```
set_default_spot(name)
```

Makes a saved spot the one used when a tool is called without coordinates: a bare
`surf_forecast()`, and the tide/astronomy/elevation tools with no `lat`/`lng`. The
choice is stored in the spot file, so it survives restarts.

Returns `default`, `default_source`, `key`, `spot` and `file`. If
`SURF_PAL_DEFAULT_SPOT` is set in the environment it wins over the file, and the
reply explains that. No quota cost.

---

## check_api_key

```
check_api_key()
```

Validates the key and reports `quota` and the endpoint `cost` (0) on Stormglass;
with Open-Meteo it performs a free keyless reachability check. Run it after
configuring the server.
