"""One test per status code in the contract's ingest matrix."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from trailhead_worker.api_client import PostOutcome, TrailheadClient

OBSERVED_AT = datetime(2026, 8, 10, 6, 0, tzinfo=timezone.utc)


def observation():
    from trailhead_worker.models import Observation

    return Observation(
        observed_at=OBSERVED_AT,
        precipitation_mm_24h=4.0,
        precipitation_mm_72h=22.0,
        temperature_c=14.5,
        snow_depth_cm=0.0,
    )


def client_for(handler, **kwargs) -> TrailheadClient:
    async def no_sleep(_seconds):
        return None

    return TrailheadClient(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        "http://api.test",
        sleep=no_sleep,
        **kwargs,
    )


async def test_201_is_created():
    client = client_for(lambda r: httpx.Response(201, json={"trail_id": "t_a"}))
    assert await client.post_observation("t_a", observation()) is PostOutcome.CREATED


async def test_200_is_the_idempotent_repost():
    """Contract: re-posting (trail_id, observed_at) returns 200, not a duplicate."""
    client = client_for(lambda r: httpx.Response(200, json={"trail_id": "t_a"}))
    assert (
        await client.post_observation("t_a", observation())
        is PostOutcome.ALREADY_RECORDED
    )


async def test_404_with_the_contract_body_is_an_unknown_trail():
    client = client_for(lambda r: httpx.Response(404, json={"detail": "unknown trail"}))
    assert (
        await client.post_observation("t_a", observation())
        is PostOutcome.UNKNOWN_TRAIL
    )


async def test_404_from_the_router_is_reported_as_a_missing_endpoint():
    """`trailhead-api` has not deployed ingest, so every POST 404s from the router.

    If this were classified as 'unknown trail' the worker would skip every
    trail on every cycle and look perfectly healthy doing it.
    """
    client = client_for(lambda r: httpx.Response(404, json={"detail": "Not Found"}))
    assert (
        await client.post_observation("t_a", observation())
        is PostOutcome.NO_SUCH_ENDPOINT
    )


async def test_422_is_dropped_without_retrying():
    attempts = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(422, json={"detail": "bad"})

    client = client_for(handler)
    assert await client.post_observation("t_a", observation()) is PostOutcome.REJECTED
    assert len(attempts) == 1, "retrying a malformed body cannot help"


async def test_5xx_is_retried_and_then_succeeds():
    attempts = []

    def handler(request):
        attempts.append(request)
        if len(attempts) < 3:
            return httpx.Response(503)
        return httpx.Response(201, json={})

    client = client_for(handler)
    assert await client.post_observation("t_a", observation()) is PostOutcome.CREATED
    assert len(attempts) == 3


async def test_persistent_5xx_gives_up_after_max_attempts():
    attempts = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(500)

    client = client_for(handler, max_attempts=3)
    assert await client.post_observation("t_a", observation()) is PostOutcome.FAILED
    assert len(attempts) == 3


async def test_transport_errors_are_retried_then_reported_as_failed():
    attempts = []

    def handler(request):
        attempts.append(request)
        raise httpx.ConnectError("refused", request=request)

    client = client_for(handler, max_attempts=2)
    assert await client.post_observation("t_a", observation()) is PostOutcome.FAILED
    assert len(attempts) == 2


async def test_the_posted_body_matches_the_contract():
    captured = {}

    def handler(request):
        captured.update(__import__("json").loads(request.content))
        return httpx.Response(201, json={})

    client = client_for(handler)
    await client.post_observation("t_ridgeway", observation())

    assert captured == {
        "observed_at": "2026-08-10T06:00:00Z",
        "precipitation_mm_24h": 4.0,
        "precipitation_mm_72h": 22.0,
        "temperature_c": 14.5,
        "snow_depth_cm": 0.0,
    }


async def test_the_post_url_matches_the_contract():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(201, json={})

    client = client_for(handler)
    await client.post_observation("t_ridgeway", observation())
    assert seen["url"] == "http://api.test/api/v1/trails/t_ridgeway/observations"


async def test_list_trails_unwraps_the_trails_key():
    payload = {
        "trails": [
            {
                "id": "t_a",
                "name": "A",
                "surface": "dirt",
                "elevation_m": 10,
                "latitude": 1.0,
                "longitude": 2.0,
            }
        ]
    }
    client = client_for(lambda r: httpx.Response(200, json=payload))
    trails = await client.list_trails()

    assert [t.id for t in trails] == ["t_a"]
    assert trails[0].coordinates() == (1.0, 2.0)
