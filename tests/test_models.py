from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from trailhead_worker.models import (
    MissingCoordinates,
    Observation,
    Trail,
    WeatherReading,
    to_iso_z,
)


def test_timestamps_use_a_z_suffix_not_an_offset():
    moment = datetime(2026, 8, 10, 6, 0, tzinfo=timezone.utc)
    assert to_iso_z(moment) == "2026-08-10T06:00:00Z"


def test_non_utc_timestamps_are_converted_rather_than_relabelled():
    moment = datetime(2026, 8, 10, 8, 0, tzinfo=timezone(timedelta(hours=2)))
    assert to_iso_z(moment) == "2026-08-10T06:00:00Z"


def test_naive_datetimes_are_refused():
    with pytest.raises(ValueError):
        to_iso_z(datetime(2026, 8, 10, 6, 0))


def test_body_carries_exactly_the_five_contract_fields():
    observation = Observation(
        observed_at=datetime(2026, 8, 10, 6, 0, tzinfo=timezone.utc),
        precipitation_mm_24h=4.0,
        precipitation_mm_72h=22.0,
        temperature_c=14.5,
        snow_depth_cm=0.0,
    )
    assert observation.to_body() == {
        "observed_at": "2026-08-10T06:00:00Z",
        "precipitation_mm_24h": 4.0,
        "precipitation_mm_72h": 22.0,
        "temperature_c": 14.5,
        "snow_depth_cm": 0.0,
    }


def test_body_never_contains_a_status():
    """Contract section 3: the API derives conditions, the worker reports facts."""
    observation = Observation.from_reading(
        WeatherReading(
            observed_at=datetime(2026, 8, 10, 6, 0, tzinfo=timezone.utc),
            precipitation_mm_24h=0.0,
            precipitation_mm_72h=0.0,
            temperature_c=1.0,
            snow_depth_cm=40.0,
        )
    )
    assert "status" not in observation.to_body()


def test_trail_parses_coordinates_when_the_api_serialises_them():
    trail = Trail.from_api(
        {
            "id": "t_ridgeway",
            "name": "Ridgeway Loop",
            "surface": "dirt",
            "elevation_m": 340,
            "latitude": 51.5,
            "longitude": -1.2,
        }
    )
    assert trail.coordinates() == (51.5, -1.2)


def test_trail_without_coordinates_raises_rather_than_defaulting():
    """A contract section 1 violation. It must fail loudly, not poll (0, 0)."""
    trail = Trail.from_api(
        {
            "id": "t_ridgeway",
            "name": "Ridgeway Loop",
            "surface": "dirt",
            "elevation_m": 340,
            "condition": {"status": "unknown"},
        }
    )
    with pytest.raises(MissingCoordinates) as excinfo:
        trail.coordinates()
    assert "t_ridgeway" in str(excinfo.value)
