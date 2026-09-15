"""Open-Meteo adapter.

Chosen because it needs no API key, which keeps the worker deployable without
secret handling. The choice is worker-private and reversible: nothing outside
this module knows the provider's name or its field spellings.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import httpx

from trailhead_worker.models import WeatherReading
from trailhead_worker.providers.base import ProviderError

ENDPOINT = "https://api.open-meteo.com/v1/forecast"

# 72 h of history, plus the current hour. Open-Meteo counts `past_days` in whole
# days, so 4 covers a 72 h window regardless of what time of day we ask.
PAST_DAYS = 4


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_hour(stamp: str) -> datetime:
    """Open-Meteo emits `2026-08-10T06:00` with no zone; with timezone=UTC it is UTC."""
    return datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)


def accumulate(
    times: list[str],
    precipitation: list[float | None],
    hours: int,
    now: datetime,
) -> float:
    """Sum precipitation over the `hours` ending at `now`, inclusive.

    Nulls are treated as zero rather than as a reason to fail: providers leave
    gaps in recent hours routinely, and a missing hour is far more likely to
    mean "no rain recorded" than "this whole reading is void".
    """
    window_start = now - timedelta(hours=hours)
    total = 0.0
    for stamp, value in zip(times, precipitation):
        if value is None:
            continue
        moment = _parse_hour(stamp)
        if window_start < moment <= now:
            total += value
    return round(total, 2)


def _latest_complete_hour(
    times: list[str], series: list[list[float | None]], now: datetime
) -> int:
    """Index of the most recent hour at or before `now` where every series has a value.

    `/v1/forecast` returns 168 forecast hours from 0:00 today, and those hours
    carry model values, not nulls. The last complete row is therefore days
    ahead of the present, and contract section 3.2 rejects an `observed_at`
    more than 5 minutes in the future with a 422 -- every post would be refused
    and no trail would ever be derived. The clock decides where the present is,
    not the shape of the data.
    """
    for index in reversed(range(len(times))):
        if _parse_hour(times[index]) > now:
            continue
        if all(s[index] is not None for s in series):
            return index
    raise ProviderError(
        f"no hour at or before {now.isoformat()} has a complete set of readings"
    )


class OpenMeteoProvider:
    def __init__(
        self,
        client: httpx.AsyncClient,
        endpoint: str = ENDPOINT,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._client = client
        self._endpoint = endpoint
        self._clock = clock

    async def fetch(self, latitude: float, longitude: float) -> WeatherReading:
        params = {
            "latitude": latitude,
            "longitude": longitude,
            "hourly": "precipitation,temperature_2m,snow_depth",
            "past_days": PAST_DAYS,
            "timezone": "UTC",
        }
        try:
            response = await self._client.get(self._endpoint, params=params)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPError as exc:
            raise ProviderError(f"open-meteo request failed: {exc}") from exc
        except ValueError as exc:
            raise ProviderError(f"open-meteo returned invalid JSON: {exc}") from exc

        return self._to_reading(payload, self._clock())

    @staticmethod
    def _to_reading(payload: dict, now: datetime) -> WeatherReading:
        try:
            hourly = payload["hourly"]
            times = hourly["time"]
            precipitation = hourly["precipitation"]
            temperature = hourly["temperature_2m"]
            snow_depth = hourly["snow_depth"]
        except (KeyError, TypeError) as exc:
            raise ProviderError(f"open-meteo response missing fields: {exc}") from exc

        if not times:
            raise ProviderError("open-meteo returned an empty series")

        index = _latest_complete_hour(
            times, [precipitation, temperature, snow_depth], now
        )
        observed_at = _parse_hour(times[index])

        # Only hours up to and including the observation count towards rainfall;
        # the tail of the array is forecast, and forecast is not observation.
        observed_times = times[: index + 1]
        observed_precipitation = precipitation[: index + 1]

        return WeatherReading(
            observed_at=observed_at,
            precipitation_mm_24h=accumulate(
                observed_times, observed_precipitation, 24, observed_at
            ),
            precipitation_mm_72h=accumulate(
                observed_times, observed_precipitation, 72, observed_at
            ),
            temperature_c=float(temperature[index]),
            # Open-Meteo reports snow depth in metres; the contract wants cm.
            snow_depth_cm=round(float(snow_depth[index]) * 100.0, 1),
        )
