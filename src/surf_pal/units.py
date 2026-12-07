"""Unit conversion and direction helpers.

Stormglass speaks SI: metres, metres per second, Celsius, and degrees "from"
(direction the wind or swell comes from, 0° = north).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

M_TO_FT = 3.280839895013123
MPS_TO_MPH = 2.2369362920544
MPS_TO_KNOTS = 1.9438444924406

COMPASS_POINTS = (
    "N",
    "NNE",
    "NE",
    "ENE",
    "E",
    "ESE",
    "SE",
    "SSE",
    "S",
    "SSW",
    "SW",
    "WSW",
    "W",
    "WNW",
    "NW",
    "NNW",
)

Relation = str


@dataclass(frozen=True)
class UnitSystem:
    key: str
    height: str
    speed: str
    temperature: str
    height_factor: float
    speed_factor: float
    fahrenheit: bool = False


UNIT_SYSTEMS: dict[str, UnitSystem] = {
    "metric": UnitSystem("metric", "m", "m/s", "°C", 1.0, 1.0),
    "imperial": UnitSystem("imperial", "ft", "mph", "°F", M_TO_FT, MPS_TO_MPH, True),
    "surf": UnitSystem("surf", "ft", "kn", "°C", M_TO_FT, MPS_TO_KNOTS),
}


def unit_system(key: str) -> UnitSystem:
    try:
        return UNIT_SYSTEMS[key]
    except KeyError:
        raise ValueError(
            f"Unknown units '{key}'. Use one of: {', '.join(sorted(UNIT_SYSTEMS))}."
        ) from None


def convert_height(meters: float | None, units: UnitSystem) -> float | None:
    return None if meters is None else round(meters * units.height_factor, 1)


def convert_speed(mps: float | None, units: UnitSystem) -> float | None:
    return None if mps is None else round(mps * units.speed_factor, 1)


def convert_temperature(celsius: float | None, units: UnitSystem) -> float | None:
    if celsius is None:
        return None
    value = celsius * 9.0 / 5.0 + 32.0 if units.fahrenheit else celsius
    return round(value, 1)


def compass(degrees: float | None) -> str | None:
    """16-point compass label for a bearing in degrees."""
    if degrees is None:
        return None
    index = int((degrees % 360.0) / 22.5 + 0.5) % 16
    return COMPASS_POINTS[index]


def angle_difference(a: float, b: float) -> float:
    """Smallest absolute angle between two bearings, in degrees (0-180)."""
    diff = abs((a - b) % 360.0)
    return 360.0 - diff if diff > 180.0 else diff


def circular_mean(degrees: list[float]) -> float | None:
    """Mean of bearings, correctly handling the 0/360 wrap."""
    if not degrees:
        return None
    # A bearing of d means "coming from d" == pointing towards d + 180;
    # averaging the vectors is wrap-safe either way (they are opposites).
    x = sum(math.cos(math.radians(d)) for d in degrees)
    y = sum(math.sin(math.radians(d)) for d in degrees)
    if abs(x) < 1e-9 and abs(y) < 1e-9:
        return None
    return math.degrees(math.atan2(y, x)) % 360.0


def wind_relation(wind_from: float | None, offshore_from: float | None) -> Relation | None:
    """Classify wind against the spot's offshore direction."""
    if wind_from is None or offshore_from is None:
        return None
    diff = angle_difference(wind_from, offshore_from)
    if diff <= 45:
        return "offshore"
    if diff <= 90:
        return "cross-offshore"
    if diff <= 135:
        return "cross-onshore"
    return "onshore"


def swell_alignment(swell_from: float | None, facing: float | None) -> Relation | None:
    """Classify how well the swell lines up with the direction the break faces."""
    if swell_from is None or facing is None:
        return None
    diff = angle_difference(swell_from, facing)
    if diff <= 50:
        return "aligned"
    if diff <= 100:
        return "oblique"
    return "mismatched"
