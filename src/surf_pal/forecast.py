"""Turn canonical forecast data into tool-facing rows, scores and summaries.

Nothing in this module knows which provider produced the data.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .config import DEFAULT_IDEAL_HEIGHT_M, DEFAULT_IDEAL_PERIOD_S, Spot
from .providers.base import AstronomyDay, ForecastHour
from .surf import dominant_direction, factors, rate, score_hour, swell_off_degrees
from .timeutil import day_name, local_date, local_iso, local_label, parse_when
from .units import (
    UnitSystem,
    compass,
    convert_height,
    convert_speed,
    convert_temperature,
    wind_relation,
)
from .units import swell_alignment as alignment_of


def sample_hours(
    hours: list[ForecastHour], start: datetime, end: datetime, step: int
) -> list[tuple[datetime, ForecastHour]]:
    step = max(1, int(step))
    sampled: list[tuple[datetime, ForecastHour]] = []
    for hour in hours:
        moment = hour.time
        if moment < start - timedelta(minutes=5) or moment > end:
            continue
        if step > 1 and int((moment - start).total_seconds() // 3600) % step:
            continue
        sampled.append((moment, hour))
    sampled.sort(key=lambda item: item[0])
    return sampled


def _degree(value: float | None) -> int | None:
    return None if value is None else round(value) % 360


def _model_spread(hour: ForecastHour, field: str) -> tuple[float, float] | None:
    values = hour.model_values.get(field)
    if not isinstance(values, dict):
        return None
    numbers = sorted(
        float(item)
        for item in values.values()
        if isinstance(item, (int, float)) and not isinstance(item, bool)
    )
    if len(numbers) < 2:
        return None
    return numbers[0], numbers[-1]


def _confidence(primary_m: float | None, spread_m: tuple[float, float]) -> str | None:
    """How much the models agree on wave height."""
    if primary_m is None:
        return None
    width = spread_m[1] - spread_m[0]
    if width <= max(0.25, primary_m * 0.2):
        return "high"
    if width <= max(0.5, primary_m * 0.4):
        return "medium"
    return "low"


def build_surf_hour(
    hour: ForecastHour,
    *,
    units: UnitSystem,
    tz: ZoneInfo,
    spot: Spot | None,
) -> dict[str, Any]:
    wave_height_m = hour.wave_height_m
    swell_height_m = hour.swell_height_m
    wave_period_s = hour.wave_period_s
    swell_period_s = hour.swell_period_s
    wave_direction = _degree(hour.wave_direction_deg)
    swell_direction = _degree(hour.swell_direction_deg)
    secondary = hour.secondary_swell
    secondary_height_m = secondary.height_m if secondary else None
    secondary_period_s = secondary.period_s if secondary else None
    secondary_direction = _degree(secondary.direction_deg) if secondary else None
    wind_speed_ms = hour.wind_speed_ms
    wind_gust_ms = hour.wind_gust_ms
    wind_direction = _degree(hour.wind_direction_deg)
    water_c = hour.water_temperature_c
    air_c = hour.air_temperature_c
    cloud = hour.cloud_cover_pct
    rain = hour.precipitation_mm
    sea_level_m = hour.sea_level_m

    facing = spot.facing_degrees if spot else None
    offshore_from = spot.offshore_from if spot else None
    relation = wind_relation(wind_direction, offshore_from)
    swell_from = swell_direction if swell_direction is not None else wave_direction
    alignment = alignment_of(swell_from, facing)
    off_degrees = swell_off_degrees(swell_from, facing)

    height_for_score = wave_height_m if wave_height_m is not None else swell_height_m
    # Combined wave period is dragged down by local wind waves; the swell period is
    # the honest signal for how much energy is arriving.
    period_for_score = swell_period_s if swell_period_s is not None else wave_period_s
    ideal_height = spot.ideal_swell_height_m if spot else DEFAULT_IDEAL_HEIGHT_M
    ideal_period = spot.ideal_swell_period_s if spot else DEFAULT_IDEAL_PERIOD_S

    score = score_hour(
        wave_height_m=height_for_score,
        wave_period_s=period_for_score,
        wind_speed_ms=wind_speed_ms,
        wind_relation=relation,
        swell_alignment=alignment,
        ideal_height_m=ideal_height,
        ideal_period_s=ideal_period,
    )

    row: dict[str, Any] = {
        "time": hour.time.isoformat(),
        "time_local": local_iso(hour.time, tz),
        "label": local_label(hour.time, tz),
        "wave": {
            "height": convert_height(wave_height_m, units),
            "period_s": None if wave_period_s is None else round(wave_period_s, 1),
            "direction_deg": wave_direction,
            "direction": compass(wave_direction),
        },
        "swell": {
            "height": convert_height(swell_height_m, units),
            "period_s": None if swell_period_s is None else round(swell_period_s, 1),
            "direction_deg": swell_direction,
            "direction": compass(swell_direction),
        },
        "wind": {
            "speed": convert_speed(wind_speed_ms, units),
            "gust": convert_speed(wind_gust_ms, units),
            "direction_deg": wind_direction,
            "direction": compass(wind_direction),
            "relation": relation,
        },
        "water_temperature": convert_temperature(water_c, units),
        "air_temperature": convert_temperature(air_c, units),
        "cloud_cover": None if cloud is None else round(cloud),
        "precipitation": None if rain is None else round(rain, 2),
        "sea_level": convert_height(sea_level_m, units),
        "swell_alignment": alignment,
        "score": score,
        "rating": rate(
            score,
            wave_height_m=height_for_score,
            wind_speed_ms=wind_speed_ms,
            wind_relation=relation,
        ),
        "factors": factors(
            wave_height_m=height_for_score,
            wave_period_s=period_for_score,
            wind_speed_ms=wind_speed_ms,
            wind_gust_ms=wind_gust_ms,
            wind_relation=relation,
            alignment=alignment,
            swell_off_degrees=off_degrees,
            units=units.speed,
            speed_value=convert_speed(wind_speed_ms, units),
        ),
        # Stripped before returning; keeps unit-independent values for summarising.
        "_height_m": height_for_score,
    }
    if secondary_height_m is not None:
        row["secondary_swell"] = {
            "height": convert_height(secondary_height_m, units),
            "period_s": None if secondary_period_s is None else round(secondary_period_s, 1),
            "direction_deg": secondary_direction,
            "direction": compass(secondary_direction),
        }

    spread: dict[str, list[float]] = {}
    wave_spread = _model_spread(hour, "wave_height")
    if wave_spread is not None:
        spread["wave_height"] = [
            convert_height(wave_spread[0], units) or 0.0,
            convert_height(wave_spread[1], units) or 0.0,
        ]
        row["confidence"] = _confidence(wave_height_m, wave_spread)
    swell_period_spread = _model_spread(hour, "swell_period")
    if swell_period_spread is not None:
        spread["swell_period"] = [
            round(swell_period_spread[0], 1),
            round(swell_period_spread[1], 1),
        ]
    wind_spread = _model_spread(hour, "wind_speed")
    if wind_spread is not None:
        spread["wind_speed"] = [
            convert_speed(wind_spread[0], units) or 0.0,
            convert_speed(wind_spread[1], units) or 0.0,
        ]
    if spread:
        row["model_spread"] = spread
    return row


def strip_private(hours: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for hour in hours:
        hour.pop("_height_m", None)
    return hours


def best_window(hours: list[dict[str, Any]], tz: ZoneInfo, size: int = 2) -> dict[str, Any] | None:
    """Best contiguous stretch of sampled hours, by mean score."""
    scored = [
        (index, hour)
        for index, hour in enumerate(hours)
        if hour.get("score") is not None and hour.get("_height_m") is not None
    ]
    if not scored:
        return None
    block_size = min(size, len(scored))
    best: tuple[float, int] | None = None
    for position in range(len(scored) - block_size + 1):
        block = scored[position : position + block_size]
        indices = [index for index, _ in block]
        if indices != list(range(indices[0], indices[0] + block_size)):
            continue  # gap in the data, not a real window
        mean = sum(float(hour["score"]) for _, hour in block) / block_size
        if best is None or mean > best[0]:
            best = (mean, position)
    if best is None:
        return None
    mean, position = best
    block = [hour for _, hour in scored[position : position + block_size]]
    first, last = block[0], block[-1]
    start = parse_when(first["time"])
    end = parse_when(last["time"])
    assert start is not None and end is not None
    step = 1.0
    if len(block) > 1:
        second = parse_when(block[1]["time"])
        if second is not None:
            step = max(1.0, (second - start).total_seconds() / 3600.0)
    best_hour = max(block, key=lambda hour: hour["score"] or 0.0)
    return {
        "start_local": local_iso(start, tz),
        "end_local": local_iso(end + timedelta(hours=step), tz),
        "label": f"{first['label']} - {local_label(end + timedelta(hours=step), tz)}",
        "mean_score": round(mean, 1),
        "rating": best_hour["rating"],
        "samples": block_size,
        "span_hours": round((end - start).total_seconds() / 3600.0 + step, 1),
    }


def summarise(hours: list[dict[str, Any]], tz: ZoneInfo, units: UnitSystem) -> dict[str, Any]:
    by_day: dict[str, list[dict[str, Any]]] = {}
    for hour in hours:
        moment = parse_when(hour["time"])
        if moment is None:
            continue
        by_day.setdefault(local_date(moment, tz), []).append(hour)

    days: list[dict[str, Any]] = []
    for date, items in sorted(by_day.items()):
        heights = [h["_height_m"] for h in items if h.get("_height_m") is not None]
        swell_dirs = [
            h["swell"]["direction_deg"] for h in items if h["swell"]["direction_deg"] is not None
        ] or [h["wave"]["direction_deg"] for h in items if h["wave"]["direction_deg"] is not None]
        winds = [h["wind"]["speed"] for h in items if h["wind"]["speed"] is not None]
        relations = [h["wind"]["relation"] for h in items if h["wind"]["relation"]]
        best = max(items, key=lambda h: h["score"] if h["score"] is not None else -1)
        moment = parse_when(best["time"])
        assert moment is not None
        days.append(
            {
                "date": date,
                "day": day_name(moment, tz),
                "wave_height_min": convert_height(min(heights), units) if heights else None,
                "wave_height_max": convert_height(max(heights), units) if heights else None,
                "dominant_swell": dominant_direction(swell_dirs),
                "wind_speed_max": round(max(winds), 1) if winds else None,
                "dominant_wind": Counter(relations).most_common(1)[0][0] if relations else None,
                "best_time_local": best["label"],
                "best_score": best["score"],
                "best_rating": best["rating"],
            }
        )

    return {
        "best_window": best_window(hours, tz),
        "days": days,
    }


def astronomy_day_dict(day: AstronomyDay, tz: ZoneInfo) -> dict[str, Any]:
    def local(value: datetime | None) -> str | None:
        return local_iso(value, tz) if value else None

    if day.daylight_known:
        daylight = None if day.daylight_hours is None else round(day.daylight_hours, 1)
    elif day.sunrise and day.sunset:
        daylight = round((day.sunset - day.sunrise).total_seconds() / 3600.0, 1)
    else:
        daylight = None

    return {
        "date": local_date(day.time, tz),
        "day": day_name(day.time, tz),
        "sunrise": local(day.sunrise),
        "sunset": local(day.sunset),
        "civil_dawn": local(day.civil_dawn),
        "civil_dusk": local(day.civil_dusk),
        "nautical_dawn": local(day.nautical_dawn),
        "nautical_dusk": local(day.nautical_dusk),
        "astronomical_dawn": local(day.astronomical_dawn),
        "astronomical_dusk": local(day.astronomical_dusk),
        "daylight_hours": daylight,
        "moonrise": local(day.moonrise),
        "moonset": local(day.moonset),
        "moon_illumination": day.moon_illumination,
        "moon_phase": {
            "current": day.moon_phase_current,
            "closest": day.moon_phase_closest,
        },
    }
