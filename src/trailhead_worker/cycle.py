"""One polling cycle, and the buffer that survives an API outage.

The cycle's contract with the rest of the worker: it never raises for an
expected failure. A weather provider that is down, a trail the API does not
know, an API that is refusing writes -- all of these are degraded freshness,
not a crash, and not a reason to stop polling the other trails.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from trailhead_worker.api_client import PostOutcome, TrailheadClient
from trailhead_worker.models import MissingCoordinates, Observation, Trail
from trailhead_worker.providers.base import ProviderError, WeatherProvider

logger = logging.getLogger(__name__)

# Bounded on purpose. An unbounded buffer turns a long API outage into a memory
# leak, and the System Design already accepts losing unposted observations --
# the next poll supersedes them anyway.
DEFAULT_BUFFER_LIMIT = 500


@dataclass
class CycleReport:
    """What one cycle did. Returned rather than logged so tests can assert on it."""

    posted: int = 0
    already_recorded: int = 0
    unknown_trails: int = 0
    rejected: int = 0
    provider_failures: int = 0
    missing_coordinates: int = 0
    buffered: int = 0
    superseded: int = 0
    trails_seen: int = 0
    endpoint_missing: bool = False
    failures: list[str] = field(default_factory=list)

    @property
    def wrote_nothing(self) -> bool:
        return self.trails_seen > 0 and (self.posted + self.already_recorded) == 0


class ObservationBuffer:
    """Observations the API would not take yet, retried on the next cycle."""

    def __init__(self, limit: int = DEFAULT_BUFFER_LIMIT) -> None:
        self._items: deque[tuple[str, Observation]] = deque(maxlen=limit)

    def add(self, trail_id: str, observation: Observation) -> None:
        if len(self._items) == self._items.maxlen:
            logger.warning("observation buffer is full; dropping the oldest entry")
        self._items.append((trail_id, observation))

    def drain(self) -> list[tuple[str, Observation]]:
        items = list(self._items)
        self._items.clear()
        return items

    def __len__(self) -> int:
        return len(self._items)


class PollingCycle:
    def __init__(
        self,
        client: TrailheadClient,
        provider: WeatherProvider,
        buffer: ObservationBuffer | None = None,
    ) -> None:
        self._client = client
        self._provider = provider
        self._buffer = buffer if buffer is not None else ObservationBuffer()
        # The newest observed_at this worker has successfully landed per trail.
        # Guards the replay hazard documented on `_deliver`.
        self._latest_landed: dict[str, datetime] = {}

    async def run_once(self) -> CycleReport:
        report = CycleReport()

        # Retry anything the API refused last time, before adding to the pile.
        # Draining first is what keeps a cycle's own posts in ascending time
        # order: buffered readings are older than the poll about to happen.
        for trail_id, observation in self._buffer.drain():
            if self._is_superseded(trail_id, observation):
                report.superseded += 1
                continue
            await self._deliver(trail_id, observation, report)

        try:
            trails = await self._client.list_trails()
        except Exception as exc:  # noqa: BLE001 - the API being unreachable is expected
            logger.warning("could not fetch the trail catalogue: %s", exc)
            report.failures.append(f"list_trails: {exc}")
            return report

        report.trails_seen = len(trails)
        for trail in trails:
            await self._poll_trail(trail, report)

        report.buffered = len(self._buffer)
        self._warn_if_silently_idle(report)
        return report

    async def _poll_trail(self, trail: Trail, report: CycleReport) -> None:
        try:
            latitude, longitude = trail.coordinates()
        except MissingCoordinates as exc:
            report.missing_coordinates += 1
            report.failures.append(str(exc))
            return

        try:
            reading = await self._provider.fetch(latitude, longitude)
        except ProviderError as exc:
            # Log, retry next cycle, derive nothing. Never write a guess.
            logger.warning("weather lookup failed for %s: %s", trail.id, exc)
            report.provider_failures += 1
            report.failures.append(f"{trail.id}: {exc}")
            return

        await self._deliver(trail.id, Observation.from_reading(reading), report)

    def _is_superseded(self, trail_id: str, observation: Observation) -> bool:
        """True if a newer reading for this trail has already landed.

        The API derives a trail's condition from the observation it was just
        sent, not from the newest one it holds. So re-posting a buffered
        reading after a newer one has landed does not merely waste a call --
        it moves the trail's condition backwards onto older weather, stamps it
        with a current `derived_at`, and the read surface then reports it with
        `stale: false`. Verified against a running API: a trail reading `good`
        went to `impassable` on a six-hour-old reading, and stayed there,
        because the corrective re-post is idempotent and derives nothing.

        Dropping the reading loses nothing: a newer observation for the same
        trail has already superseded it.
        """
        landed = self._latest_landed.get(trail_id)
        if landed is None or observation.observed_at > landed:
            return False
        logger.info(
            "dropping buffered observation for %s at %s; %s has already landed",
            trail_id,
            observation.observed_at.isoformat(),
            landed.isoformat(),
        )
        return True

    async def _deliver(
        self, trail_id: str, observation: Observation, report: CycleReport
    ) -> None:
        outcome = await self._client.post_observation(trail_id, observation)

        if outcome in (PostOutcome.CREATED, PostOutcome.ALREADY_RECORDED):
            landed = self._latest_landed.get(trail_id)
            if landed is None or observation.observed_at > landed:
                self._latest_landed[trail_id] = observation.observed_at

        if outcome is PostOutcome.CREATED:
            report.posted += 1
        elif outcome is PostOutcome.ALREADY_RECORDED:
            report.already_recorded += 1
        elif outcome is PostOutcome.UNKNOWN_TRAIL:
            report.unknown_trails += 1
        elif outcome is PostOutcome.REJECTED:
            report.rejected += 1
        elif outcome is PostOutcome.NO_SUCH_ENDPOINT:
            report.endpoint_missing = True
            self._buffer.add(trail_id, observation)
        elif outcome is PostOutcome.FAILED:
            self._buffer.add(trail_id, observation)

    @staticmethod
    def _warn_if_silently_idle(report: CycleReport) -> None:
        """Say so loudly when a cycle looked busy but wrote nothing.

        Without this, an undeployed ingest endpoint or a catalogue with no
        coordinates produces a worker that polls on schedule, logs at info, and
        never writes an observation -- indistinguishable from healthy operation
        unless somebody reads the API's data.
        """
        if not report.wrote_nothing:
            return
        if report.endpoint_missing:
            logger.error(
                "cycle wrote nothing: the ingest endpoint is not deployed. "
                "%d observations buffered.",
                report.buffered,
            )
        elif report.missing_coordinates:
            logger.error(
                "cycle wrote nothing: %d of %d trails came back without "
                "coordinates, so no weather could be fetched.",
                report.missing_coordinates,
                report.trails_seen,
            )
        else:
            logger.error(
                "cycle wrote nothing across %d trails; conditions are going stale.",
                report.trails_seen,
            )
