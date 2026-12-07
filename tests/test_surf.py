"""Tests for surf scoring."""

from __future__ import annotations

import pytest

from surf_pal.surf import (
    factors,
    period_score,
    rate,
    score_hour,
    size_score,
    swell_off_degrees,
    wind_score,
)


def test_size_score_peaks_in_ideal_range() -> None:
    ideal = (1.0, 2.0)
    # Full marks anywhere inside the band.
    assert size_score(1.0, ideal) == 4.0
    assert size_score(1.5, ideal) == 4.0
    assert size_score(2.0, ideal) == 4.0
    # Tapers off outside it, faster when the wave is too small.
    assert size_score(0.3, ideal) < 0.5
    assert size_score(4.5, ideal) < 0.5
    assert 2.0 < size_score(2.6, ideal) < 4.0


def test_period_score_saturates() -> None:
    ideal = (8.0, 14.0)
    assert period_score(4.0, ideal) == 0.0
    assert period_score(14.0, ideal) == pytest.approx(3.0)
    assert period_score(20.0, ideal) == pytest.approx(3.0)
    assert 0 < period_score(10.0, ideal) < 3.0


def test_offshore_beats_onshore() -> None:
    assert wind_score(5.0, "offshore") > wind_score(5.0, "onshore")
    assert wind_score(5.0, None) > 0


def test_strong_wind_is_capped() -> None:
    assert wind_score(14.0, "offshore") < wind_score(6.0, "offshore")


def test_score_rewards_clean_aligned_days() -> None:
    good = score_hour(
        wave_height_m=1.5,
        wave_period_s=13.0,
        wind_speed_ms=3.0,
        wind_relation="offshore",
        swell_alignment="aligned",
        ideal_height_m=(1.0, 2.0),
        ideal_period_s=(9.0, 15.0),
    )
    bad = score_hour(
        wave_height_m=1.5,
        wave_period_s=6.0,
        wind_speed_ms=11.0,
        wind_relation="onshore",
        swell_alignment="mismatched",
        ideal_height_m=(1.0, 2.0),
        ideal_period_s=(9.0, 15.0),
    )
    assert good is not None and bad is not None
    assert good > bad
    assert 0 <= bad <= 10


def test_score_is_none_without_waves() -> None:
    assert (
        score_hour(
            wave_height_m=None,
            wave_period_s=10,
            wind_speed_ms=2,
            wind_relation=None,
            swell_alignment=None,
            ideal_height_m=(1.0, 2.0),
            ideal_period_s=(8.0, 14.0),
        )
        is None
    )


def test_rate_special_cases() -> None:
    assert rate(8.0, wave_height_m=0.2, wind_speed_ms=1, wind_relation="offshore") == "flat"
    assert rate(6.0, wave_height_m=1.5, wind_speed_ms=16, wind_relation="offshore") == "blown out"
    assert rate(6.0, wave_height_m=1.5, wind_speed_ms=12, wind_relation="onshore") == "blown out"
    assert rate(9.0, wave_height_m=1.5, wind_speed_ms=3, wind_relation="offshore") == "epic"
    assert rate(6.6, wave_height_m=1.5, wind_speed_ms=3, wind_relation="offshore") == "good"
    assert rate(None, wave_height_m=None, wind_speed_ms=None, wind_relation=None) == "unknown"


def test_factors_explain_the_call() -> None:
    notes = factors(
        wave_height_m=1.6,
        wave_period_s=14.0,
        wind_speed_ms=4.0,
        wind_gust_ms=9.0,
        wind_relation="offshore",
        alignment="aligned",
        swell_off_degrees=5.0,
        units="kn",
        speed_value=7.8,
    )
    assert any("offshore" in note for note in notes)
    assert any("long-period" in note for note in notes)
    assert any("gusty" in note for note in notes)
    assert any("lines up" in note for note in notes)


def test_swell_off_degrees_wraps() -> None:
    assert swell_off_degrees(350, 10) == 20
    assert swell_off_degrees(None, 10) is None
