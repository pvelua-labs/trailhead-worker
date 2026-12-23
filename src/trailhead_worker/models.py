"""The shapes the worker moves between.

`Observation` is the one that matters: it is the POST body from the API
Contract, and nothing else may be added to it. In particular there is no
`status` field, and there will not be one -- the API derives conditions, the
worker reports facts about weather (contract section 3).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date as date_type, datetime, timezone

# Contract section 9.2: the API rejects a forecast carrying more than this.
# It is a maximum, not an expectation -- Open-Meteo yields 14 complete future
# days today, because its 16th row is all-null and today is excluded.
MAX_FORECAST_DAYS = 15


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

    `archived` (N4, Contract §13 as reworked 2026-12-23): since the Brief
    reversed the default-read rule, an archived trail is no longer excluded
    from `GET /api/v1/trails` -- it stays listed, flagged `archived: true`,
    until `?include_archived=false` is explicitly passed (which the worker
    never does; see `TrailheadClient.list_trails`). A trail from a payload
    with no `archived` key is treated as not archived, since that is every
    catalogue element the API served before this field existed.
    """

    id: str
    name: str
    surface: str
    elevation_m: int | None = None
    latitude: float | None = None
    longitude: float | None = None
    condition: TrailCondition = field(default_factory=TrailCondition)
    archived: bool = False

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
                archived=bool(payload.get("archived", False)),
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


@dataclass(frozen=True)
class ForecastDay:
    """One day of a forecast: contract section 9.2.

    Every field is one the provider actually returns, and all are required --
    the API rejects a day missing any of them, so an incomplete day is never
    built rather than built and refused. There is no status here and never will
    be: the API derives a status per day (section 9.4), the worker sends facts.
    """

    date: date_type
    precipitation_mm: float
    precipitation_probability_max_pct: int
    temperature_min_c: float
    temperature_max_c: float
    snowfall_cm: float

    def to_body(self) -> dict:
        return {
            "date": self.date.isoformat(),
            "precipitation_mm": self.precipitation_mm,
            "precipitation_probability_max_pct": self.precipitation_probability_max_pct,
            "temperature_min_c": self.temperature_min_c,
            "temperature_max_c": self.temperature_max_c,
            "snowfall_cm": self.snowfall_cm,
        }


@dataclass(frozen=True)
class Forecast:
    """One whole forecast for one trail: the POST body of contract section 9.2.

    `retrieved_at` is the instant the worker fetched this from the provider, and
    it is the API's ordering key -- a newer one replaces the trail's whole
    forecast, an older one changes nothing. It is deliberately NOT section 3.1's
    `fetched_at`, which is provenance on the observation surface and from which
    no rule may derive. Open-Meteo publishes no model run or issue time (section
    10, 2026-09-17), so the fetch instant is the only ordering key available.
    """

    retrieved_at: datetime
    days: tuple[ForecastDay, ...]

    def to_body(self) -> dict:
        return {
            "retrieved_at": to_iso_z(self.retrieved_at),
            "days": [day.to_body() for day in self.days],
        }
