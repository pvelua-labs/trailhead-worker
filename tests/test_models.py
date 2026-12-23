from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from trailhead_worker.models import (
    Forecast,
    ForecastDay,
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


def test_trail_parses_archived_flag_when_present():
    """N4 as reworked 2026-12-23: the API now serves an archived trail in the
    default read, flagged `archived: true`."""
    trail = Trail.from_api(
        {
            "id": "t_ridgeway",
            "name": "Ridgeway Loop",
            "surface": "dirt",
            "elevation_m": 340,
            "latitude": 51.5,
            "longitude": -1.2,
            "archived": True,
        }
    )
    assert trail.archived is True


def test_trail_defaults_to_not_archived_when_the_api_omits_the_field():
    """Every catalogue element the API served before this field existed, and
    any trail that has never been archived, carries no `archived` key at all."""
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
    assert trail.archived is False


def forecast_day(day=date(2026, 8, 11)) -> ForecastDay:
    return ForecastDay(
        date=day,
        precipitation_mm=10.8,
        precipitation_probability_max_pct=100,
        temperature_min_c=11.0,
        temperature_max_c=13.4,
        snowfall_cm=0.0,
    )


def test_forecast_body_matches_contract_section_9_2():
    forecast = Forecast(
        retrieved_at=datetime(2026, 8, 10, 18, 0, tzinfo=timezone.utc),
        days=(forecast_day(),),
    )
    assert forecast.to_body() == {
        "retrieved_at": "2026-08-10T18:00:00Z",
        "days": [
            {
                "date": "2026-08-11",
                "precipitation_mm": 10.8,
                "precipitation_probability_max_pct": 100,
                "temperature_min_c": 11.0,
                "temperature_max_c": 13.4,
                "snowfall_cm": 0.0,
            }
        ],
    }


def test_a_forecast_day_never_carries_a_status():
    """Contract section 4 and 9.2: the API judges, the worker reports facts."""
    body = forecast_day().to_body()

    assert "status" not in body
    assert "reason" not in body
    assert set(body) == {
        "date",
        "precipitation_mm",
        "precipitation_probability_max_pct",
        "temperature_min_c",
        "temperature_max_c",
        "snowfall_cm",
    }


def test_the_probability_is_a_json_integer_not_a_float():
    """The API's field is a strict integer 0-100, so 100.0 would be a 422.

    Dict equality cannot catch this, because `100 == 100.0` in Python -- the
    assertion has to be on the type and on what json.dumps actually emits.
    """
    body = forecast_day().to_body()
    probability = body["precipitation_probability_max_pct"]

    assert isinstance(probability, int)
    assert not isinstance(probability, bool), "a bool is an int, and is not this"
    assert '"precipitation_probability_max_pct": 100' in json.dumps(body)


def test_retrieved_at_uses_a_z_suffix_like_every_other_timestamp():
    forecast = Forecast(
        retrieved_at=datetime(2026, 8, 10, 20, 0, tzinfo=timezone(timedelta(hours=2))),
        days=(forecast_day(),),
    )
    assert forecast.to_body()["retrieved_at"] == "2026-08-10T18:00:00Z"
