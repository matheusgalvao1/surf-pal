# Scoring

Every sampled hour gets a 0-10 score and a rating. The score is a small, readable
heuristic - not a secret model - and each hour carries `factors` explaining it, so
an agent can disagree and say why.

## Inputs

| Signal | Taken from | Why |
| --- | --- | --- |
| Size | `waveHeight` | What a forecast site would quote. |
| Period | `swellPeriod` | Combined wave period is dragged down by local wind waves; the swell period is the honest energy signal. |
| Wind | `windSpeed`, `windDirection` | Direction is classified against the break's offshore bearing. |
| Alignment | `swellDirection` | Compared with the direction the break faces. |
| Ideal ranges | Spot config | A break's sweet spot; defaults `[0.8, 2.5]` m and `[8, 14]` s. |

## Formula

| Component | Points | Rule |
| --- | --- | --- |
| Size | 0-4 | Full marks inside the ideal height band; tapering outside, faster when the wave is too small than when it is too big. |
| Period | 0-3 | `(period - 6) / (ceiling - 6)`, capped at 1; `ceiling` is the spot's ideal max (default 14 s, clamped to 8-16 s). |
| Wind | 0-3 | Offshore 100 %, cross-offshore 78 %, cross 50 %, cross-onshore 25 %, onshore 8 %. Above 9 m/s ×0.75, above 12 m/s ×0.5. Without a spot, scored on speed alone. |
| Alignment | -0.8 to +0.8 | Swell within 50° of the break's window `+0.8`, within 100° `+0.2`, otherwise `-0.8`. |

The total is clamped to 0-10. Wind relation bands are 45° wide: offshore,
cross-offshore, cross-onshore, onshore.

## Ratings

| Rating | Condition |
| --- | --- |
| `flat` | Wave height under 0.4 m, whatever the score. |
| `blown out` | Wind ≥ 15 m/s, or ≥ 11 m/s onshore. |
| `epic` | Score ≥ 8 |
| `good` | ≥ 6.5 |
| `fair` | ≥ 5 |
| `poor` | below 5 |
| `unknown` | No wave data for that hour. |

## Best window and daily rollup

* `summary.best_window` is the highest-scoring pair of **consecutive sampled
  points**. At the default 3-hour sampling that is roughly a morning or afternoon
  session; at `interval_hours=1` it is a two-hour window. `samples` and
  `span_hours` make the actual span explicit.
* `summary.days` groups sampled rows by local date: min/max wave height, dominant
  swell (circular mean of the bearings), max wind, the most common wind relation,
  and the day's best hour with its score and rating.

## Model spread and confidence

Requesting every model costs the same single request, so each hour also reports:

```json
"model_spread": {"wave_height": [4.9, 7.2], "swell_period": [11.9, 14.2],
                 "wind_speed": [2.9, 5.8]},
"confidence": "medium"
```

`model_spread` is the min/max across the models that reported the parameter. On
Stormglass the primary value is the `sg` (Stormglass AI) dataset when present,
otherwise the mean of the models. Open-Meteo uses one model (`best_match` or the
selected marine model), so `model_spread` and `confidence` are omitted.

`confidence` is derived from the wave-height spread relative to the primary value:

| Confidence | Wave-height spread |
| --- | --- |
| `high` | ≤ max(0.25 m, 20 % of the value) |
| `medium` | ≤ max(0.5 m, 40 % of the value) |
| `low` | wider than that |

Low confidence means the models disagree - treat the number, and especially any
turn in the forecast, with suspicion. It is absent when only one model reports.

## Tuning a spot

* **`facing_degrees`** is the single biggest improvement. It enables the wind
  relation and the alignment term. Roughly right is enough; the bands are wide.
* **`ideal_swell_height_m`** sets what "good size" means. A break that only works
  above 1.5 m should have `[1.5, 3.0]`; a longboard beach break might use
  `[0.6, 1.5]`.
* **`ideal_swell_period_s`** should reflect what the break needs; sheltered spots
  often want `[10, 18]`.
* **`offshore_wind_from`** overrides the default (the inverse of `facing_degrees`)
  for breaks where the good wind is not exactly offshore.

## Limitations

* It is a heuristic tuned for a human's go/no-go decision, not a competition
  forecast. Two breaks with the same numbers can surf differently.
* Both forecast providers are models; onshore reefs, banks and local bathymetry are
  not in them.
* `sea_level` in a forecast row is **not tide** (it is a small residual relative to
  MSL). Use `tide_extremes` or `tide_sea_level`.
* Not a safety tool: rocks, rips, crowds and local rules are on you.
