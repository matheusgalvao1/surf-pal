"""Tests for time parsing and window clamping."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from surf_pal.timeutil import (
    api_timestamp,
    clamp_window,
    local_iso,
    parse_when,
    resolve_timezone,
)


def test_parse_now_rounds_to_the_hour() -> None:
    parsed = parse_when("now")
    assert parsed is not None
    assert parsed.minute == 0 and parsed.second == 0
    assert parsed.tzinfo is not None


def test_parse_iso_assumes_utc_when_naive() -> None:
    parsed = parse_when("2026-12-08T06:30")
    assert parsed == datetime(2026, 12, 8, 6, 30, tzinfo=UTC)


def test_parse_naive_iso_in_a_given_timezone() -> None:
    sao_paulo = resolve_timezone("America/Sao_Paulo")
    parsed = parse_when("2026-12-08T06:30", tz=sao_paulo)
    assert parsed == datetime(2026, 12, 8, 9, 30, tzinfo=UTC)


def test_parse_explicit_offset_wins_over_timezone() -> None:
    sao_paulo = resolve_timezone("America/Sao_Paulo")
    parsed = parse_when("2026-12-08T06:30Z", tz=sao_paulo)
    assert parsed == datetime(2026, 12, 8, 6, 30, tzinfo=UTC)


def test_parse_offset_with_z_suffix() -> None:
    assert parse_when("2026-12-08T06:30:00Z") == datetime(2026, 12, 8, 6, 30, tzinfo=UTC)


def test_parse_relative_offsets() -> None:
    base = parse_when("now")
    assert base is not None
    assert parse_when("+6h") == base + timedelta(hours=6)
    assert parse_when("+2d") == base + timedelta(days=2)


def test_parse_invalid_message_is_helpful() -> None:
    with pytest.raises(ValueError, match="Could not parse"):
        parse_when("next full moon")


def test_parse_empty_returns_default() -> None:
    fallback = datetime(2026, 1, 1, tzinfo=UTC)
    assert parse_when("", default=fallback) == fallback
    assert parse_when(None, default=fallback) == fallback


def test_clamp_window_caps_length() -> None:
    start = datetime(2026, 12, 8, tzinfo=UTC)
    _, end = clamp_window(start, None, hours=1000, max_hours=336)
    assert end - start == timedelta(hours=336)


def test_clamp_window_rejects_backwards_range() -> None:
    start = datetime(2026, 12, 8, tzinfo=UTC)
    with pytest.raises(ValueError, match="after 'start'"):
        clamp_window(start, start - timedelta(hours=1), hours=24, max_hours=336)


def test_api_timestamp_and_local_iso() -> None:
    moment = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    assert api_timestamp(moment) == "2026-12-08T09:00:00+00:00"
    assert local_iso(moment, resolve_timezone("America/Sao_Paulo")) == "2026-12-08T06:00-03:00"


def test_unknown_timezone_is_a_value_error() -> None:
    with pytest.raises(ValueError, match="Unknown timezone"):
        resolve_timezone("Mars/Olympus_Mons")
