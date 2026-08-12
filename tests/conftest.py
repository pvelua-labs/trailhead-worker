from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

BASE = datetime(2026, 8, 10, 6, 0, tzinfo=timezone.utc)


def hours_ending(end: datetime, count: int) -> list[str]:
    """`count` hourly stamps ending at `end`, oldest first, Open-Meteo style."""
    return [
        (end - timedelta(hours=count - 1 - i)).strftime("%Y-%m-%dT%H:%M")
        for i in range(count)
    ]


@pytest.fixture
def open_meteo_payload():
    """Build an Open-Meteo response with controllable series.

    Defaults to a flat, dry, mild 96 h so a test only has to state the thing it
    actually cares about.
    """

    def build(
        *,
        hours: int = 96,
        precipitation: list[float | None] | None = None,
        temperature: list[float | None] | None = None,
        snow_depth_m: list[float | None] | None = None,
        end: datetime = BASE,
    ) -> dict:
        times = hours_ending(end, hours)
        return {
            "hourly": {
                "time": times,
                "precipitation": (
                    precipitation if precipitation is not None else [0.0] * hours
                ),
                "temperature_2m": (
                    temperature if temperature is not None else [14.5] * hours
                ),
                "snow_depth": (
                    snow_depth_m if snow_depth_m is not None else [0.0] * hours
                ),
            }
        }

    return build
