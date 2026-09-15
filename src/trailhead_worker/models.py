"""The shapes the worker moves between.

`Observation` is the one that matters: it is the POST body from the API
Contract, and nothing else may be added to it. In particular there is no
`status` field, and there will not be one -- the API derives conditions, the
worker reports facts about weather (contract section 3).
"""

from __future__ import annotations

from dataclasses import dataclass, field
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
class TrailCondition:
    """A trail's condition as the read surface serves it (contract section 1).

    Deliberately not shared with the ingest response's condition, which has a
    different shape. The worker reads only what it acts on: whether any
    derivation exists yet (`derived_at` is null until one does).
    """

    status: str | None = None
    derived_at: datetime | None = None

    @classmethod
    def from_api(cls, payload: object) -> TrailCondition:
        if payload is None:
            return cls()
        if not isinstance(payload, dict):
            raise ValueError(f"condition is not an object: {payload!r}")
        stamp = payload.get("derived_at")
        return cls(
            status=payload.get("status"),
            derived_at=None if stamp is None else datetime.fromisoformat(stamp),
        )


@dataclass(frozen=True)
class Trail:
    """A trail as the API serves it.

    `latitude` and `longitude` are Optional so that a trail listed without them
    can be reported rather than polled at a default -- see `coordinates()`.
    """

    id: str
    name: str
    surface: str
    elevation_m: int | None = None
    latitude: float | None = None
    longitude: float | None = None
    condition: TrailCondition = field(default_factory=TrailCondition)

    @classmethod
    def from_api(cls, payload: object) -> Trail:
        """Parse one catalogue element. Raises `MalformedTrail` if it is unusable."""
        if not isinstance(payload, dict):
            raise MalformedTrail(None, f"not an object: {payload!r}")
        trail_id = payload.get("id")
        if not isinstance(trail_id, str) or not trail_id:
            raise MalformedTrail(None, "it has no id")
        try:
            return cls(
                id=trail_id,
                name=payload["name"],
                surface=payload["surface"],
                elevation_m=payload.get("elevation_m"),
                latitude=payload.get("latitude"),
                longitude=payload.get("longitude"),
                condition=TrailCondition.from_api(payload.get("condition")),
            )
        except KeyError as exc:
            raise MalformedTrail(trail_id, f"missing {exc}") from exc
        except (TypeError, ValueError) as exc:
            raise MalformedTrail(trail_id, str(exc)) from exc

    def coordinates(self) -> tuple[float, float]:
        """The weather call's input. Raises if the API withheld them.

        This is deliberately loud. Contract section 1 makes coordinates part of
        the read surface; defaulting to (0, 0) or skipping quietly would turn a
        contract violation into a worker that polls the Gulf of Guinea, or
        runs forever and reports nothing.
        """
        if self.latitude is None or self.longitude is None:
            raise MissingCoordinates(self.id)
        return self.latitude, self.longitude


class MalformedTrail(Exception):
    """A catalogue element the worker cannot use. Skipped, never fatal to a cycle."""

    def __init__(self, trail_id: str | None, reason: str) -> None:
        super().__init__(reason)
        self.trail_id = trail_id
        self.reason = reason


class MissingCoordinates(Exception):
    """The API served a trail without coordinates, so it cannot be polled."""

    def __init__(self, trail_id: str) -> None:
        super().__init__(
            f"trail {trail_id!r} was listed without latitude/longitude, which "
            f"contract section 1 requires; the worker cannot poll a weather "
            f"provider without them and will not substitute a default."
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
