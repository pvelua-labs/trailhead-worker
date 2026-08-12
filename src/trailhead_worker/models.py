"""The shapes the worker moves between.

`Observation` is the one that matters: it is the POST body from the API
Contract, and nothing else may be added to it. In particular there is no
`status` field, and there will not be one -- the API derives conditions, the
worker reports facts about weather (contract section 3).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone


def to_iso_z(moment: datetime) -> str:
    """Format as ISO-8601 UTC with a `Z` suffix, as the contract requires.

    Python renders UTC as `+00:00`, which the contract does not use.
    """
    if moment.tzinfo is None:
        raise ValueError(f"refusing to serialise a naive datetime: {moment!r}")
    return (
        moment.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


@dataclass(frozen=True)
class Trail:
    """A trail as the API serves it.

    `latitude` and `longitude` are Optional only because the API does not
    currently serialise them -- see `coordinates()`. Once the contract change
    lands they are always present in practice.
    """

    id: str
    name: str
    surface: str
    elevation_m: int | None = None
    latitude: float | None = None
    longitude: float | None = None

    @classmethod
    def from_api(cls, payload: dict) -> Trail:
        return cls(
            id=payload["id"],
            name=payload["name"],
            surface=payload["surface"],
            elevation_m=payload.get("elevation_m"),
            latitude=payload.get("latitude"),
            longitude=payload.get("longitude"),
        )

    def coordinates(self) -> tuple[float, float]:
        """The weather call's input. Raises if the API withheld them.

        This is deliberately loud. `trailhead-api` stores latitude and
        longitude but does not yet serialise them, which leaves the worker with
        nothing to poll. Defaulting to (0, 0) or skipping quietly would turn a
        contract gap into a worker that runs forever and reports nothing.
        """
        if self.latitude is None or self.longitude is None:
            raise MissingCoordinates(self.id)
        return self.latitude, self.longitude


class MissingCoordinates(Exception):
    """The API served a trail without coordinates, so it cannot be polled."""

    def __init__(self, trail_id: str) -> None:
        super().__init__(
            f"trail {trail_id!r} has no latitude/longitude. The API stores them "
            f"but does not serialise them on GET /api/v1/trails; the worker "
            f"cannot poll a weather provider without them."
        )
        self.trail_id = trail_id


@dataclass(frozen=True)
class WeatherReading:
    """What a provider gives us, already normalised to the contract's units."""

    observed_at: datetime
    precipitation_mm_24h: float
    precipitation_mm_72h: float
    temperature_c: float
    snow_depth_cm: float


@dataclass(frozen=True)
class Observation:
    """The POST body for `/api/v1/trails/{id}/observations`. Five fields."""

    observed_at: datetime
    precipitation_mm_24h: float
    precipitation_mm_72h: float
    temperature_c: float
    snow_depth_cm: float

    @classmethod
    def from_reading(cls, reading: WeatherReading) -> Observation:
        return cls(
            observed_at=reading.observed_at,
            precipitation_mm_24h=reading.precipitation_mm_24h,
            precipitation_mm_72h=reading.precipitation_mm_72h,
            temperature_c=reading.temperature_c,
            snow_depth_cm=reading.snow_depth_cm,
        )

    def to_body(self) -> dict:
        return {
            "observed_at": to_iso_z(self.observed_at),
            "precipitation_mm_24h": self.precipitation_mm_24h,
            "precipitation_mm_72h": self.precipitation_mm_72h,
            "temperature_c": self.temperature_c,
            "snow_depth_cm": self.snow_depth_cm,
        }
