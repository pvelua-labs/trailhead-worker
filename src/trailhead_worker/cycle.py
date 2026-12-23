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

from trailhead_worker.api_client import ForecastOutcome, PostOutcome, TrailheadClient
from trailhead_worker.models import MissingCoordinates, Observation, Trail
from trailhead_worker.providers.base import ProviderError, WeatherProvider

logger = logging.getLogger(__name__)

# Bounded on purpose. An unbounded buffer turns a long API outage into a memory
# leak, and the System Design already accepts losing unposted observations --
# the next poll supersedes them anyway.
DEFAULT_BUFFER_LIMIT = 500

# How the underived-trail alarm names a trail's last outcome. Worded for someone
# reading the log with neither service's code open.
_OUTCOME_DESCRIPTIONS = {
    PostOutcome.CREATED: "observation accepted (201)",
    PostOutcome.ALREADY_RECORDED: "observation already recorded (200)",
    PostOutcome.UNKNOWN_TRAIL: "the API answered unknown trail (404)",
    PostOutcome.REJECTED: "observation rejected as malformed (422)",
    PostOutcome.UNAUTHORIZED: "observation rejected: missing or wrong credential (401)",
    PostOutcome.ARCHIVED: "observation rejected: trail is archived (409)",
    PostOutcome.NO_SUCH_ENDPOINT: "ingest endpoint missing; observation buffered",
    PostOutcome.FAILED: "the API refused the write; observation buffered",
}


@dataclass
class CycleReport:
    """What one cycle did. Returned rather than logged so tests can assert on it."""

    posted: int = 0
    already_recorded: int = 0
    unknown_trails: int = 0
    rejected: int = 0
    unauthorized: int = 0
    archived: int = 0
    skipped_archived: int = 0
    provider_failures: int = 0
    missing_coordinates: int = 0
    malformed_trails: int = 0
    forecasts_replaced: int = 0
    forecasts_not_newer: int = 0
    forecast_failures: int = 0
    buffered: int = 0
    superseded: int = 0
    trails_seen: int = 0
    endpoint_missing: bool = False
    unobserved: list[str] = field(default_factory=list)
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
        # Guards the replay documented on `_is_superseded`.
        self._latest_landed: dict[str, datetime] = {}
        # Successful catalogue reads so far, the listing in which each trail was
        # first seen, and what last happened when the worker tried to observe it.
        # All in memory: see `_check_observed` for why that is enough.
        self._listings = 0
        self._first_seen: dict[str, int] = {}
        self._last_outcome: dict[str, str] = {}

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
            catalogue = await self._client.list_trails()
        except Exception as exc:  # noqa: BLE001 - the API being unreachable is expected
            logger.warning("could not fetch the trail catalogue: %s", exc)
            report.failures.append(f"list_trails: {exc}")
            return report

        self._listings += 1
        for problem in catalogue.malformed:
            logger.error("%s", problem)
            report.failures.append(problem)
        report.malformed_trails = len(catalogue.malformed)

        report.trails_seen = len(catalogue.trails)
        for trail in catalogue.trails:
            if trail.archived:
                self._skip_archived(trail, report)
                continue
            self._check_observed(trail, report)
            await self._poll_trail(trail, report)

        report.buffered = len(self._buffer)
        self._warn_if_silently_idle(report)
        return report

    def _skip_archived(self, trail: Trail, report: CycleReport) -> None:
        """N4 as reworked 2026-12-23 (Brief §3/N4; Contract §13 corrected).

        The API no longer excludes an archived trail from the default
        `GET /api/v1/trails` -- it is flagged `archived: true` and stays
        listed indefinitely (not deleted: its observations, conditions and
        forecast stay stored). Discovery alone can therefore no longer stop
        the worker from polling it; this is the new, explicit code that does.

        Deliberately skips `_check_observed` too: the w2 never-derived alarm
        exists to catch a trail that should have a condition but doesn't. An
        archived trail is not expected to ever derive one again, so it must
        never enter `_first_seen` / raise `unobserved` -- not "the alarm
        happens to stay silent," but "this trail is no longer a candidate for
        it," matching the pre-rework outcome (silence) for a different reason.
        A trail archived mid-flight, after being seen once already, simply
        stops being checked from this listing onward -- it cannot still be
        flagged a cycle later, because it is never looked at again.
        """
        report.skipped_archived += 1
        self._last_outcome[trail.id] = "archived; not polled"

    def _check_observed(self, trail: Trail, report: CycleReport) -> None:
        """Say so loudly when a listed trail has still never been derived.

        Contract section 10 (2026-09-15), guarantee (w2): a trail still listed
        with `derived_at` null one full poll cycle after the worker first saw it
        is a bug, logged at ERROR every cycle until it clears. Without this, a
        trail created through the API that never gets observed reads `unknown`
        forever while both services look healthy.

        First sight is held in memory only. A restart treats every trail as new,
        which delays the alarm by one cycle and can never raise a false one.

        N4, as reworked 2026-12-23: an archived trail no longer drops out of
        the default listing (Brief §3/N4; Contract §13 corrected 2026-12-23,
        amending but not deleting the 2026-12-21 entry that said the opposite).
        It is instead routed to `_skip_archived` in `run_once` before it ever
        reaches this method, so this method still never has to special-case
        it -- the exclusion happens one call earlier than it used to, not
        inside this method.
        """
        first_seen = self._first_seen.setdefault(trail.id, self._listings)
        if trail.condition.derived_at is not None or first_seen == self._listings:
            return
        logger.error(
            "trail %s has no derived condition a full poll cycle after the worker "
            "first listed it; last outcome: %s",
            trail.id,
            self._last_outcome.get(trail.id, "no attempt recorded"),
        )
        report.unobserved.append(trail.id)

    async def _poll_trail(self, trail: Trail, report: CycleReport) -> None:
        try:
            latitude, longitude = trail.coordinates()
        except MissingCoordinates as exc:
            self._last_outcome[trail.id] = "listed without coordinates"
            report.missing_coordinates += 1
            report.failures.append(str(exc))
            return

        await self._poll_observation(trail, latitude, longitude, report)
        await self._poll_forecast(trail, latitude, longitude, report)

    async def _poll_observation(
        self, trail: Trail, latitude: float, longitude: float, report: CycleReport
    ) -> None:
        try:
            reading = await self._provider.fetch(latitude, longitude)
        except ProviderError as exc:
            # Log, retry next cycle, derive nothing. Never write a guess.
            logger.warning("weather lookup failed for %s: %s", trail.id, exc)
            self._last_outcome[trail.id] = f"weather lookup failed: {exc}"
            report.provider_failures += 1
            report.failures.append(f"{trail.id}: {exc}")
            return

        await self._deliver(trail.id, Observation.from_reading(reading), report)

    async def _poll_forecast(
        self, trail: Trail, latitude: float, longitude: float, report: CycleReport
    ) -> None:
        """Send this trail's forecast. Contract section 9.2.

        Guarantee (w3), contract section 10: a forecast is NEVER buffered. If
        the post fails, the body is dropped here and the next cycle sends a
        freshly fetched one. A forecast is a whole-body replacement ordered by
        `retrieved_at`, so replaying an old body a cycle later could only move a
        trail's forecast backwards -- the failure section 4.1 settled for
        observations, which the buffer exists to prevent on that surface and
        which no buffer can prevent on this one.
        """
        try:
            forecast = await self._provider.fetch_forecast(latitude, longitude)
        except ProviderError as exc:
            logger.warning("forecast lookup failed for %s: %s", trail.id, exc)
            report.forecast_failures += 1
            report.failures.append(f"{trail.id} forecast: {exc}")
            return

        outcome = await self._client.post_forecast(trail.id, forecast)
        if outcome is ForecastOutcome.REPLACED:
            report.forecasts_replaced += 1
        elif outcome is ForecastOutcome.NOT_NEWER:
            report.forecasts_not_newer += 1
        else:
            report.forecast_failures += 1
            report.failures.append(f"{trail.id} forecast: {outcome.value}")

    def _is_superseded(self, trail_id: str, observation: Observation) -> bool:
        """True if a newer reading for this trail has already landed.

        Since contract section 4.1 was settled (option B, 2026-09-15) the API
        derives only from the newest `observed_at` it holds for a trail, so an
        older reading is stored and answered 201 with the standing condition --
        it can no longer move a condition backwards. Dropping it is still right,
        since it is a write that can change nothing, but it is no longer what
        keeps conditions correct.

        Under the rule B replaced (derive from the last observation posted) it
        was: verified against a running API, a trail reading `good` went to
        `impassable` on a six-hour-old reading and stayed there.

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
        self._last_outcome[trail_id] = _OUTCOME_DESCRIPTIONS[outcome]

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
        elif outcome is PostOutcome.UNAUTHORIZED:
            # N1: retrying with the same bad credential cannot help -- same
            # reasoning as REJECTED. Never buffered: a buffered-forever 401
            # would spin silently instead of being visible in the report.
            report.unauthorized += 1
        elif outcome is PostOutcome.ARCHIVED:
            # N4: retrying cannot un-archive a trail. Never buffered, same
            # reasoning as UNAUTHORIZED/REJECTED -- but this is steady-state,
            # expected behaviour once a trail is archived, not a fault, so it
            # gets its own counter rather than being folded into `rejected` or
            # treated as a cause of the silent-idle alarm. This path is now
            # reached only for a trail archived *after* this cycle's listing
            # (so it was still unflagged when `run_once` polled it) -- a
            # trail already flagged `archived: true` at listing time never
            # reaches `_poll_trail` at all; see `_skip_archived`.
            report.archived += 1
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

        N4, as reworked 2026-12-23: an all-archived cycle is still deliberately
        not named here as a cause. Before the rework this relied on an archived
        trail dropping out of the next listing; now it stays listed but is
        explicitly skipped (`_skip_archived`), so `trails_seen` can legitimately
        be nonzero with every trail archived and nothing posted. Either way
        there is no persistent "stuck" state to name as there is for a bad
        credential or a missing endpoint, both of which stay wrong until
        someone intervenes outside the worker -- an operator does not need to
        act on an all-archived cycle, so the generic branch below still covers
        it without inventing a specific cause.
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
        elif report.unauthorized:
            logger.error(
                "cycle wrote nothing: %d observations rejected for missing or "
                "wrong credential. Check the worker's TRAILHEAD_SERVICE_TOKEN.",
                report.unauthorized,
            )
        else:
            logger.error(
                "cycle wrote nothing across %d trails; conditions are going stale.",
                report.trails_seen,
            )
