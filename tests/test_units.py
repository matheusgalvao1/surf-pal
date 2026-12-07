"""Tests for unit conversion and direction helpers."""

from __future__ import annotations

import pytest

from surf_pal.units import (
    angle_difference,
    circular_mean,
    compass,
    convert_height,
    convert_speed,
    convert_temperature,
    swell_alignment,
    unit_system,
    wind_relation,
)


def test_compass_points() -> None:
    assert compass(0) == "N"
    assert compass(359) == "N"
    assert compass(90) == "E"
    assert compass(180.4) == "S"
    assert compass(270) == "W"
    assert compass(None) is None


def test_angle_difference_wraps() -> None:
    assert angle_difference(350, 10) == 20
    assert angle_difference(10, 350) == 20
    assert angle_difference(90, 270) == 180
    assert angle_difference(45, 45) == 0


def test_circular_mean_handles_wrap() -> None:
    mean = circular_mean([350, 10])
    assert mean is not None
    assert mean < 5 or mean > 355
    assert circular_mean([]) is None


def test_unit_systems() -> None:
    metric = unit_system("metric")
    assert convert_height(2.0, metric) == 2.0
    assert convert_speed(5.0, metric) == 5.0
    assert convert_temperature(20.0, metric) == 20.0

    imperial = unit_system("imperial")
    assert convert_height(2.0, imperial) == 6.6
    assert convert_speed(5.0, imperial) == 11.2
    assert convert_temperature(20.0, imperial) == 68.0

    surf = unit_system("surf")
    assert surf.height == "ft"
    assert surf.speed == "kn"
    assert convert_speed(10.0, surf) == 19.4
    assert convert_temperature(20.0, surf) == 20.0


def test_unknown_units_raise() -> None:
    with pytest.raises(ValueError, match="Unknown units"):
        unit_system("furlongs")


@pytest.mark.parametrize(
    ("wind_from", "offshore_from", "expected"),
    [
        (350, 350, "offshore"),
        (10, 350, "offshore"),
        (300, 350, "cross-offshore"),
        (250, 350, "cross-onshore"),
        (170, 350, "onshore"),
    ],
)
def test_wind_relation(wind_from: float, offshore_from: float, expected: str) -> None:
    assert wind_relation(wind_from, offshore_from) == expected


def test_wind_relation_needs_both_directions() -> None:
    assert wind_relation(None, 350) is None
    assert wind_relation(350, None) is None


def test_swell_alignment() -> None:
    assert swell_alignment(170, 170) == "aligned"
    assert swell_alignment(110, 170) == "oblique"
    assert swell_alignment(20, 170) == "mismatched"
    assert swell_alignment(None, 170) is None
