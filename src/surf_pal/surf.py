"""Surf scoring: turn numbers into "is it worth paddling out?".

The score is a deliberately simple, documented heuristic, not a secret formula:

* **Size (0-4)** - Gaussian around the break's ideal swell height.
* **Period (0-3)** - longer period scores higher, saturating at the ideal max.
* **Wind (0-3)** - offshore is clean, onshore is junk; strong wind caps the score.
* **Alignment (+0.8 / +0.2 / -0.8)** - how close the swell is to the break's window.

Total is clamped to 0-10 and mapped to a rating. Every hour also carries short
``factors`` strings so the agent can explain *why* a window is good.
"""

from __future__ import annotations

import math
from typing import Any

from .units import angle_difference, circular_mean, compass

RATING_THRESHOLDS = ((8.0, "epic"), (6.5, "good"), (5.0, "fair"), (3.5, "poor"))
ALIGNMENT_BONUS = {"aligned": 0.8, "oblique": 0.2, "mismatched": -0.8}
WIND_QUALITY = {
    "offshore": 1.0,
    "cross-offshore": 0.78,
    "cross": 0.5,
    "cross-onshore": 0.25,
    "onshore": 0.08,
}


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def size_score(wave_height_m: float, ideal: tuple[float, float]) -> float:
    """Full marks inside the ideal band, tapering outside it.

    Tapers faster when the wave is smaller than the band than when it is bigger:
    too small is a wasted paddle, too big is only a problem for the spot's league.
    """
    low, high = ideal
    if low <= wave_height_m <= high:
        return 4.0
    span = high - low
    if wave_height_m < low:
        distance = low - wave_height_m
        sigma = max(span * 0.45, 0.25)
    else:
        distance = wave_height_m - high
        sigma = max(span * 0.9, 0.5)
    return 4.0 * math.exp(-((distance / sigma) ** 2))


def period_score(wave_period_s: float, ideal: tuple[float, float]) -> float:
    ceiling = max(min(ideal[1], 16.0), 8.0)
    return 3.0 * _clamp((wave_period_s - 6.0) / (ceiling - 6.0), 0.0, 1.0)


def wind_score(wind_speed_ms: float, relation: str | None) -> float:
    if relation in WIND_QUALITY:
        factor = WIND_QUALITY[relation]
    else:
        # No spot geometry: fall back to pure speed.
        factor = _clamp(1.0 - wind_speed_ms / 18.0, 0.0, 1.0)
    if wind_speed_ms >= 12.0:
        factor *= 0.5
    elif wind_speed_ms >= 9.0:
        factor *= 0.75
    return 3.0 * factor


def score_hour(
    *,
    wave_height_m: float | None,
    wave_period_s: float | None,
    wind_speed_ms: float | None,
    wind_relation: str | None,
    swell_alignment: str | None,
    ideal_height_m: tuple[float, float],
    ideal_period_s: tuple[float, float],
) -> float | None:
    if wave_height_m is None:
        return None

    total = size_score(wave_height_m, ideal_height_m)
    if wave_period_s is not None:
        total += period_score(wave_period_s, ideal_period_s)
    else:
        total += 1.5  # neutral when the source omits period
    if wind_speed_ms is not None:
        total += wind_score(wind_speed_ms, wind_relation)
    else:
        total += 1.5
    total += ALIGNMENT_BONUS.get(swell_alignment or "", 0.0)
    return round(_clamp(total, 0.0, 10.0), 1)


def rate(
    score: float | None,
    *,
    wave_height_m: float | None,
    wind_speed_ms: float | None,
    wind_relation: str | None,
) -> str:
    if wave_height_m is None or score is None:
        return "unknown"
    if wave_height_m < 0.4:
        return "flat"
    if wind_speed_ms is not None and wind_speed_ms >= 15.0:
        return "blown out"
    if wind_relation == "onshore" and wind_speed_ms is not None and wind_speed_ms >= 11.0:
        return "blown out"
    for threshold, label in RATING_THRESHOLDS:
        if score >= threshold:
            return label
    return "poor"


def factors(
    *,
    wave_height_m: float | None,
    wave_period_s: float | None,
    wind_speed_ms: float | None,
    wind_gust_ms: float | None,
    wind_relation: str | None,
    alignment: str | None,
    swell_off_degrees: float | None,
    units: str,
    speed_value: float | None,
) -> list[str]:
    """Short, human-readable reasons behind the score."""
    notes: list[str] = []
    if wind_relation:
        speed = f"{speed_value:g} {units}" if speed_value is not None else "wind"
        notes.append(f"{wind_relation} {speed}")
    if (
        wind_gust_ms is not None
        and wind_speed_ms is not None
        and wind_gust_ms >= wind_speed_ms * 1.6
    ):
        notes.append("gusty")
    if wave_period_s is not None:
        if wave_period_s >= 13:
            notes.append(f"long-period {wave_period_s:.0f}s swell")
        elif wave_period_s < 7:
            notes.append(f"short-period {wave_period_s:.0f}s windswell")
    if alignment == "aligned":
        notes.append("swell lines up with the break")
    elif alignment == "oblique" and swell_off_degrees is not None:
        notes.append(f"swell {swell_off_degrees:.0f}° off the ideal window")
    elif alignment == "mismatched" and swell_off_degrees is not None:
        notes.append(f"swell {swell_off_degrees:.0f}° outside the break's window")
    if wave_height_m is not None and wave_height_m < 0.4:
        notes.append("barely any wave")
    return notes


def dominant_direction(degrees: list[float]) -> dict[str, Any] | None:
    mean = circular_mean(degrees)
    if mean is None:
        return None
    return {"degrees": round(mean), "compass": compass(mean)}


def swell_off_degrees(swell_from: float | None, facing: float | None) -> float | None:
    if swell_from is None or facing is None:
        return None
    return round(angle_difference(swell_from, facing))
