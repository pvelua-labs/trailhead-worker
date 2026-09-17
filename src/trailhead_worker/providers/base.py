"""The provider seam.

Which weather provider the worker uses is a worker-private decision (contract
section 4). Keeping it behind this narrow protocol is what lets the tests
fixture responses instead of calling a live provider, which the Working
Agreement section 6 requires.
"""

from __future__ import annotations

from typing import Protocol

from trailhead_worker.models import Forecast, WeatherReading


class ProviderError(Exception):
    """The provider could not be reached, or answered with something unusable.

    The worker's response is always the same: log, back off, derive nothing.
    It never writes a guess (System Design section 7).
    """


class WeatherProvider(Protocol):
    async def fetch(self, latitude: float, longitude: float) -> WeatherReading:
        """Return the current reading for a point, in the contract's units."""
        ...

    async def fetch_forecast(self, latitude: float, longitude: float) -> Forecast:
        """Return the per-day forecast for a point, in the contract's units.

        Only days the contract accepts (section 9.2): complete days, tomorrow
        onward, unique dates, at most `MAX_FORECAST_DAYS`. Raising
        `ProviderError` when none qualify is correct -- a forecast the API would
        refuse is not worth sending.
        """
        ...
