"""Provider tests. All responses are fixtured; nothing here touches the network."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from trailhead_worker.providers.base import ProviderError
from trailhead_worker.providers.open_meteo import OpenMeteoProvider, accumulate

from conftest import BASE, hours_ending


def provider_returning(
    payload, status: int = 200, now: datetime = BASE
) -> OpenMeteoProvider:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(status, json=payload)
    )
    return OpenMeteoProvider(
        httpx.AsyncClient(transport=transport), clock=lambda: now
    )


async def test_accumulates_24h_and_72h_windows_separately(open_meteo_payload):
    # 1 mm in each of the last 96 hours: the 24 h window sees 24, the 72 h sees 72.
    payload = open_meteo_payload(hours=96, precipitation=[1.0] * 96)
    reading = await provider_returning(payload).fetch(51.5, -1.2)

    assert reading.precipitation_mm_24h == 24.0
    assert reading.precipitation_mm_72h == 72.0


async def test_rain_older_than_the_window_is_excluded(open_meteo_payload):
    # 5 mm in the oldest hour only, which is 95 h back -- outside both windows.
    precipitation = [5.0] + [0.0] * 95
    payload = open_meteo_payload(hours=96, precipitation=precipitation)
    reading = await provider_returning(payload).fetch(51.5, -1.2)

    assert reading.precipitation_mm_24h == 0.0
    assert reading.precipitation_mm_72h == 0.0


async def test_the_24h_window_is_a_subset_of_the_72h_window(open_meteo_payload):
    # 2 mm 12 h ago, 10 mm 48 h ago. Only the first is inside 24 h; both are in 72 h.
    precipitation = [0.0] * 96
    precipitation[95 - 12] = 2.0
    precipitation[95 - 48] = 10.0
    payload = open_meteo_payload(hours=96, precipitation=precipitation)
    reading = await provider_returning(payload).fetch(51.5, -1.2)

    assert reading.precipitation_mm_24h == 2.0
    assert reading.precipitation_mm_72h == 12.0


async def test_snow_depth_is_converted_from_metres_to_centimetres(open_meteo_payload):
    """Open-Meteo reports metres; the contract wants cm. Getting this backwards
    turns 20 cm of snow into 0.2, which reads as a clear trail."""
    payload = open_meteo_payload(hours=96, snow_depth_m=[0.2] * 96)
    reading = await provider_returning(payload).fetch(51.5, -1.2)

    assert reading.snow_depth_cm == 20.0


async def test_forecast_hours_after_now_are_not_treated_as_observations(
    open_meteo_payload,
):
    """`/v1/forecast` fills the hours after the present with values, not nulls.

    Taking the last complete row would stamp the observation days in the
    future -- a 422 under contract section 3.2 -- and count rain that has not
    fallen.
    """
    past, ahead = 96, 72
    precipitation = [0.0] * past + [50.0] * ahead
    precipitation[past - 1] = 1.0
    payload = open_meteo_payload(
        hours=past + ahead,
        precipitation=precipitation,
        end=BASE + timedelta(hours=ahead),
    )
    reading = await provider_returning(payload, now=BASE).fetch(51.5, -1.2)

    assert reading.observed_at == BASE
    assert reading.precipitation_mm_24h == 1.0
    assert reading.precipitation_mm_72h == 1.0


async def test_the_current_hour_is_used_once_the_clock_has_reached_it(
    open_meteo_payload,
):
    payload = open_meteo_payload(hours=96, end=BASE + timedelta(hours=1))
    reading = await provider_returning(
        payload, now=BASE + timedelta(minutes=10)
    ).fetch(51.5, -1.2)

    assert reading.observed_at == BASE


async def test_an_incomplete_current_hour_falls_back_to_the_last_complete_one(
    open_meteo_payload,
):
    hours = 96
    precipitation = [0.0] * (hours - 3) + [50.0, None, None]
    temperature = [14.5] * (hours - 3) + [14.5, None, None]
    snow = [0.0] * (hours - 3) + [0.0, None, None]
    payload = open_meteo_payload(
        hours=hours,
        precipitation=precipitation,
        temperature=temperature,
        snow_depth_m=snow,
    )
    reading = await provider_returning(payload).fetch(51.5, -1.2)

    expected = datetime.fromisoformat(hours_ending(BASE, hours)[-3]).replace(
        tzinfo=timezone.utc
    )
    assert reading.observed_at == expected
    # The 50 mm at the last complete hour counts; the incomplete hours do not.
    assert reading.precipitation_mm_24h == 50.0


async def test_a_response_entirely_in_the_future_is_an_error(open_meteo_payload):
    payload = open_meteo_payload(hours=4, end=BASE + timedelta(hours=100))
    with pytest.raises(ProviderError):
        await provider_returning(payload, now=BASE).fetch(51.5, -1.2)


async def test_missing_hours_count_as_no_rain_rather_than_failing(open_meteo_payload):
    precipitation: list[float | None] = [1.0] * 96
    precipitation[95 - 5] = None
    payload = open_meteo_payload(hours=96, precipitation=precipitation)
    reading = await provider_returning(payload).fetch(51.5, -1.2)

    assert reading.precipitation_mm_24h == 23.0


async def test_http_error_becomes_a_provider_error(open_meteo_payload):
    provider = provider_returning({"error": True}, status=503)
    with pytest.raises(ProviderError):
        await provider.fetch(51.5, -1.2)


async def test_missing_fields_become_a_provider_error():
    provider = provider_returning({"hourly": {"time": ["2026-08-10T06:00"]}})
    with pytest.raises(ProviderError):
        await provider.fetch(51.5, -1.2)


async def test_empty_series_becomes_a_provider_error():
    payload = {
        "hourly": {
            "time": [],
            "precipitation": [],
            "temperature_2m": [],
            "snow_depth": [],
        }
    }
    with pytest.raises(ProviderError):
        await provider_returning(payload).fetch(51.5, -1.2)


async def test_a_response_with_no_complete_hour_is_an_error(open_meteo_payload):
    payload = open_meteo_payload(hours=4, temperature=[None] * 4)
    with pytest.raises(ProviderError):
        await provider_returning(payload).fetch(51.5, -1.2)


def test_accumulate_window_is_exclusive_at_the_start_inclusive_at_the_end():
    """A reading exactly 24 h old is outside the 24 h window; the current hour is in."""
    end = datetime(2026, 8, 10, 6, 0, tzinfo=timezone.utc)
    times = hours_ending(end, 25)
    precipitation = [7.0] + [0.0] * 23 + [3.0]

    assert accumulate(times, precipitation, 24, end) == 3.0
