"""Cycle-level behaviour: degradation, buffering, and the silent-idle alarm."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import pytest

from trailhead_worker.cycle import ObservationBuffer, PollingCycle
from trailhead_worker.api_client import PostOutcome
from trailhead_worker.models import Observation, Trail, WeatherReading
from trailhead_worker.providers.base import ProviderError

READING = WeatherReading(
    observed_at=datetime(2026, 8, 10, 6, 0, tzinfo=timezone.utc),
    precipitation_mm_24h=4.0,
    precipitation_mm_72h=22.0,
    temperature_c=14.5,
    snow_depth_cm=0.0,
)


class FakeProvider:
    def __init__(self, reading=READING, error: Exception | None = None):
        self.reading = reading
        self.error = error
        self.calls = []

    async def fetch(self, latitude, longitude):
        self.calls.append((latitude, longitude))
        if self.error:
            raise self.error
        return self.reading


class FakeClient:
    def __init__(self, trails, outcomes=None):
        self._trails = trails
        self._outcomes = outcomes or {}
        self.posts = []
        self.list_error: Exception | None = None

    async def list_trails(self):
        if self.list_error:
            raise self.list_error
        return self._trails

    async def post_observation(self, trail_id, observation):
        self.posts.append((trail_id, observation))
        outcome = self._outcomes.get(trail_id, PostOutcome.CREATED)
        return outcome(len(self.posts)) if callable(outcome) else outcome


def trail(trail_id="t_a", *, lat=51.5, lon=-1.2):
    return Trail(
        id=trail_id, name="A", surface="dirt", elevation_m=10,
        latitude=lat, longitude=lon,
    )


async def test_a_healthy_cycle_posts_one_observation_per_trail():
    client = FakeClient([trail("t_a"), trail("t_b")])
    report = await PollingCycle(client, FakeProvider()).run_once()

    assert report.posted == 2
    assert report.trails_seen == 2
    assert [tid for tid, _ in client.posts] == ["t_a", "t_b"]


async def test_a_provider_failure_on_one_trail_does_not_stop_the_others():
    class FlakyProvider(FakeProvider):
        async def fetch(self, latitude, longitude):
            self.calls.append((latitude, longitude))
            if len(self.calls) == 1:
                raise ProviderError("upstream down")
            return READING

    client = FakeClient([trail("t_a"), trail("t_b")])
    report = await PollingCycle(client, FlakyProvider()).run_once()

    assert report.provider_failures == 1
    assert report.posted == 1
    assert [tid for tid, _ in client.posts] == ["t_b"]


async def test_a_provider_outage_writes_nothing_rather_than_guessing():
    client = FakeClient([trail("t_a")])
    provider = FakeProvider(error=ProviderError("down"))
    report = await PollingCycle(client, provider).run_once()

    assert report.posted == 0
    assert client.posts == [], "the worker must never write a guess"


async def test_an_unknown_trail_is_skipped_and_the_cycle_continues():
    client = FakeClient(
        [trail("t_a"), trail("t_b")],
        outcomes={"t_a": PostOutcome.UNKNOWN_TRAIL},
    )
    report = await PollingCycle(client, FakeProvider()).run_once()

    assert report.unknown_trails == 1
    assert report.posted == 1


async def test_failed_posts_are_buffered_and_retried_next_cycle():
    outcomes = {"t_a": PostOutcome.FAILED}
    client = FakeClient([trail("t_a")], outcomes=outcomes)
    buffer = ObservationBuffer()
    cycle = PollingCycle(client, FakeProvider(), buffer)

    first = await cycle.run_once()
    assert first.buffered == 1
    assert len(buffer) == 1

    # The API recovers; the buffered observation goes out before the new poll.
    outcomes["t_a"] = PostOutcome.CREATED
    second = await cycle.run_once()

    assert second.posted == 2, "the buffered observation plus this cycle's"
    assert len(buffer) == 0


async def test_a_buffered_reading_is_dropped_once_a_newer_one_has_landed():
    """The API derives from the observation just posted, not the newest it holds.

    Replaying an older buffered reading after a newer one landed would move the
    trail's condition backwards onto stale weather and stamp it `stale: false`.
    Reproduced against a live API before this guard existed.
    """
    older = Observation.from_reading(
        WeatherReading(
            observed_at=datetime(2026, 8, 10, 20, 0, tzinfo=timezone.utc),
            precipitation_mm_24h=12.0,
            precipitation_mm_72h=40.0,
            temperature_c=9.0,
            snow_depth_cm=0.0,
        )
    )
    buffer = ObservationBuffer()
    buffer.add("t_a", older)

    client = FakeClient([trail("t_a")])
    cycle = PollingCycle(client, FakeProvider(), buffer)

    # READING is 06:00 on 2026-08-10; the buffered one is 20:00, so on the
    # first cycle the buffered reading is genuinely newer and must be posted.
    first = await cycle.run_once()
    assert first.superseded == 0
    assert [o.observed_at.hour for _, o in client.posts] == [20, 6]

    # Now 20:00 has landed. Re-buffer it and confirm the replay is dropped.
    buffer.add("t_a", older)
    client.posts.clear()
    second = await cycle.run_once()

    assert second.superseded == 1
    assert all(o.observed_at.hour != 20 for _, o in client.posts), (
        "the superseded reading must not be replayed"
    )


async def test_a_buffered_reading_newer_than_anything_landed_is_still_sent():
    client = FakeClient([trail("t_a")], outcomes={"t_a": PostOutcome.FAILED})
    buffer = ObservationBuffer()
    cycle = PollingCycle(client, FakeProvider(), buffer)

    await cycle.run_once()
    assert len(buffer) == 1, "a failed post is buffered"

    # Nothing has landed for this trail, so the retry must go out.
    client._outcomes = {}
    client.posts.clear()
    report = await cycle.run_once()

    assert report.superseded == 0
    assert report.posted == 2


async def test_the_buffer_is_bounded_so_an_outage_cannot_leak_memory():
    buffer = ObservationBuffer(limit=2)
    observation = Observation.from_reading(READING)
    for i in range(5):
        buffer.add(f"t_{i}", observation)

    assert len(buffer) == 2
    assert [tid for tid, _ in buffer.drain()] == ["t_3", "t_4"]


async def test_a_missing_ingest_endpoint_is_flagged_not_silently_skipped():
    client = FakeClient(
        [trail("t_a"), trail("t_b")],
        outcomes={
            "t_a": PostOutcome.NO_SUCH_ENDPOINT,
            "t_b": PostOutcome.NO_SUCH_ENDPOINT,
        },
    )
    report = await PollingCycle(client, FakeProvider()).run_once()

    assert report.endpoint_missing is True
    assert report.wrote_nothing is True
    assert report.buffered == 2, "observations are kept for when ingest lands"


async def test_trails_without_coordinates_are_counted_and_reported():
    """The currently shipped API shape: no lat/lon on the read surface."""
    client = FakeClient([trail("t_a", lat=None, lon=None)])
    provider = FakeProvider()
    report = await PollingCycle(client, provider).run_once()

    assert report.missing_coordinates == 1
    assert provider.calls == [], "no weather call is possible without a point"
    assert report.wrote_nothing is True
    assert any("latitude/longitude" in f for f in report.failures)


async def test_a_cycle_that_wrote_nothing_logs_an_error(caplog):
    client = FakeClient([trail("t_a", lat=None, lon=None)])
    with caplog.at_level(logging.ERROR):
        await PollingCycle(client, FakeProvider()).run_once()

    assert any("wrote nothing" in r.message for r in caplog.records)


async def test_an_unreachable_api_degrades_instead_of_raising():
    client = FakeClient([trail("t_a")])
    client.list_error = RuntimeError("connection refused")
    report = await PollingCycle(client, FakeProvider()).run_once()

    assert report.trails_seen == 0
    assert report.failures
    assert report.wrote_nothing is False, "no trails seen is not a silent-idle cycle"
