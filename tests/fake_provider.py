"""Deterministic in-memory provider for provider-agnostic server tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from surf_pal.providers.base import (
    AstronomyDay,
    AstronomyQuery,
    Capability,
    CheckResult,
    Elevation,
    ForecastBundle,
    ForecastHour,
    ForecastQuery,
    RawPointData,
    RawPointQuery,
    SeaLevelPoint,
    SeaLevelSeries,
    Station,
    SwellComponent,
    TideExtreme,
    TideExtremes,
    TideQuery,
    UnsupportedCapability,
)

ALL_CAPABILITIES = frozenset(Capability)


def default_hours(
    start: datetime = datetime(2026, 12, 8, 0, tzinfo=UTC), count: int = 7
) -> list[ForecastHour]:
    return [
        ForecastHour(
            time=start + timedelta(hours=index),
            wave_height_m=1.5,
            wave_period_s=12.0,
            wave_direction_deg=160.0,
            swell_height_m=1.2,
            swell_period_s=12.0,
            swell_direction_deg=160.0,
            secondary_swell=SwellComponent(height_m=0.3, period_s=7.0, direction_deg=100.0),
            wind_speed_ms=3.0,
            wind_gust_ms=5.0,
            wind_direction_deg=350.0,
            water_temperature_c=22.0,
            air_temperature_c=26.0,
            cloud_cover_pct=40.0,
            precipitation_mm=0.0,
            sea_level_m=0.45,
            model_values={"wave_height": {"sg": 1.5}},
        )
        for index in range(count)
    ]


def default_tide_extremes() -> TideExtremes:
    return TideExtremes(
        extremes=[
            TideExtreme(time=datetime(2026, 12, 8, 3, tzinfo=UTC), type="high", height_m=1.2),
            TideExtreme(time=datetime(2026, 12, 8, 9, 30, tzinfo=UTC), type="low", height_m=0.2),
        ],
        station=Station(name="test-harbour", distance_km=61.0, source="sg"),
    )


def default_sea_level() -> SeaLevelSeries:
    return SeaLevelSeries(
        points=[
            SeaLevelPoint(time=datetime(2026, 12, 8, 0, tzinfo=UTC), height_m=0.4),
            SeaLevelPoint(time=datetime(2026, 12, 8, 1, tzinfo=UTC), height_m=0.7),
            SeaLevelPoint(time=datetime(2026, 12, 8, 2, tzinfo=UTC), height_m=0.5),
        ],
        station=Station(name="test-harbour", distance_km=61.0, source="sg"),
    )


def default_astronomy() -> list[AstronomyDay]:
    return [
        AstronomyDay(
            time=datetime(2026, 12, 8, 0, tzinfo=UTC),
            sunrise=datetime(2026, 12, 8, 8, tzinfo=UTC),
            sunset=datetime(2026, 12, 8, 21, 30, tzinfo=UTC),
            civil_dawn=datetime(2026, 12, 8, 7, 35, tzinfo=UTC),
            civil_dusk=datetime(2026, 12, 8, 21, 55, tzinfo=UTC),
            nautical_dawn=datetime(2026, 12, 8, 7, 8, tzinfo=UTC),
            nautical_dusk=datetime(2026, 12, 8, 22, 22, tzinfo=UTC),
            astronomical_dawn=datetime(2026, 12, 8, 6, 42, tzinfo=UTC),
            astronomical_dusk=datetime(2026, 12, 8, 22, 48, tzinfo=UTC),
            moonrise=datetime(2026, 12, 8, 17, 20, tzinfo=UTC),
            moonset=datetime(2026, 12, 8, 4, 10, tzinfo=UTC),
            moon_illumination=0.8,
            moon_phase_current="Waning gibbous",
            moon_phase_closest="Full moon",
        )
    ]


def default_stations() -> list[Station]:
    return [
        Station(name="far", lat=0.9, lng=0.9, source="sg"),
        Station(name="near", lat=0.01, lng=0.01, source="sg"),
    ]


def default_raw_data() -> RawPointData:
    return RawPointData(
        hours=[
            {
                "time": "2026-12-08T00:00:00+00:00",
                "waveHeight": {"sg": 1.5},
                "windSpeed": {"sg": 3.0},
            },
            {
                "time": "2026-12-08T01:00:00+00:00",
                "waveHeight": {"sg": 1.4},
                "windSpeed": {"sg": 2.5},
            },
        ]
    )


class FakeProvider:
    """A Provider implementation that records calls and serves canned canonical data."""

    name = "fake"
    display_name = "Fake Provider"
    max_forecast_hours = 360

    def __init__(
        self,
        *,
        hours: list[ForecastHour] | None = None,
        models: list[str] | None = None,
        primary_model: str | None = "sg",
        requests_used: int = 1,
        capabilities: frozenset[Capability] | None = None,
        quota_info_value: dict[str, Any] | None = None,
        quota_exhausted_value: bool = False,
        tide_extremes: TideExtremes | None = None,
        sea_level: SeaLevelSeries | None = None,
        astronomy: list[AstronomyDay] | None = None,
        elevation: Elevation | None = None,
        stations: list[Station] | None = None,
        raw_data: RawPointData | None = None,
        check_result: CheckResult | None = None,
        errors: dict[str, Exception] | None = None,
    ) -> None:
        self.hours = list(hours) if hours is not None else default_hours()
        self.models = list(models) if models is not None else ["sg"]
        self.primary_model = primary_model
        self.requests_used = requests_used
        self.capabilities = (
            frozenset(capabilities) if capabilities is not None else ALL_CAPABILITIES
        )
        self.quota_info_value = quota_info_value
        self.quota_exhausted_value = quota_exhausted_value
        self.tide_extremes = tide_extremes or default_tide_extremes()
        self.sea_level = sea_level or default_sea_level()
        self.astronomy = astronomy or default_astronomy()
        self.elevation = elevation or Elevation(meters=-12.3, dataset="GEBCO", distance_km=0.4)
        self.stations = stations if stations is not None else default_stations()
        self.raw_data = raw_data or default_raw_data()
        self.check_result = check_result or CheckResult(ok=True, message="API key works.", cost=0)
        self.errors = dict(errors or {})
        self.calls: list[tuple[str, Any]] = []

    @property
    def quota_exhausted(self) -> bool:
        return self.quota_exhausted_value

    def quota_info(self) -> dict[str, Any] | None:
        return self.quota_info_value

    async def aclose(self) -> None:
        return None

    def _record(self, method: str, payload: Any) -> None:
        self.calls.append((method, payload))
        error = self.errors.get(method)
        if error is not None:
            raise error

    def _require(self, capability: Capability, tool: str) -> None:
        if capability not in self.capabilities:
            raise UnsupportedCapability(self.name, tool)

    async def fetch_forecast(self, query: ForecastQuery) -> ForecastBundle:
        self._record("fetch_forecast", query)
        self._require(Capability.FORECAST, "forecast")
        return ForecastBundle(
            hours=list(self.hours),
            models=list(self.models),
            primary_model=self.primary_model,
            requests_used=self.requests_used,
            meta={},
        )

    async def fetch_tide_extremes(self, query: TideQuery) -> TideExtremes:
        self._record("fetch_tide_extremes", query)
        self._require(Capability.TIDE_EXTREMES, "tide extremes")
        return self.tide_extremes

    async def fetch_sea_level(self, query: TideQuery) -> SeaLevelSeries:
        self._record("fetch_sea_level", query)
        self._require(Capability.SEA_LEVEL, "sea level")
        return self.sea_level

    async def fetch_astronomy(self, query: AstronomyQuery) -> list[AstronomyDay]:
        self._record("fetch_astronomy", query)
        self._require(Capability.ASTRONOMY, "astronomy")
        return self.astronomy

    async def fetch_elevation(self, lat: float, lng: float) -> Elevation:
        self._record("fetch_elevation", (lat, lng))
        self._require(Capability.ELEVATION, "elevation")
        return self.elevation

    async def list_tide_stations(self, box: str) -> list[Station]:
        self._record("list_tide_stations", box)
        self._require(Capability.TIDE_STATIONS, "tide stations")
        return self.stations

    async def fetch_raw_point(self, query: RawPointQuery) -> RawPointData:
        self._record("fetch_raw_point", query)
        self._require(Capability.RAW_POINT, "raw point data")
        if query.endpoint == "elevation":
            return RawPointData(
                elevation_m=self.elevation.meters,
                elevation_dataset=self.elevation.dataset,
                elevation_distance_km=self.elevation.distance_km,
            )
        return self.raw_data

    async def check(self) -> CheckResult:
        self._record("check", None)
        return self.check_result
