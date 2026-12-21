"""One test per status code in the contract's ingest matrix."""

from __future__ import annotations

from datetime import date, datetime, timezone

import httpx

from trailhead_worker.api_client import ForecastOutcome, PostOutcome, TrailheadClient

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


def trail_item(trail_id="t_a", **overrides) -> dict:
    """One element of `GET /api/v1/trails`, never derived yet (contract section 1)."""
    item = {
        "id": trail_id,
        "name": "A",
        "surface": "dirt",
        "elevation_m": 10,
        "latitude": 1.0,
        "longitude": 2.0,
        "condition": {
            "status": "unknown",
            "reason": "no observations yet",
            "derived_at": None,
            "stale": True,
        },
    }
    item.update(overrides)
    return item


def catalogue_client(*items) -> TrailheadClient:
    payload = {"trails": list(items)}
    return client_for(lambda r: httpx.Response(200, json=payload))


async def test_list_trails_unwraps_the_trails_key():
    catalogue = await catalogue_client(trail_item("t_a")).list_trails()

    assert [t.id for t in catalogue.trails] == ["t_a"]
    assert catalogue.trails[0].coordinates() == (1.0, 2.0)
    assert catalogue.malformed == []


async def test_one_malformed_element_is_skipped_and_the_rest_are_listed():
    """Contract section 10 (2026-09-15), guarantee (w1).

    Discovery rides on this listing. If one bad element failed the whole read,
    every trail -- including any just created -- would go unobserved.
    """
    catalogue = await catalogue_client(
        trail_item("t_a"),
        {"name": "has no id"},
        {"id": "t_b", "name": "B"},
        "not an object",
        trail_item("t_c"),
    ).list_trails()

    assert [t.id for t in catalogue.trails] == ["t_a", "t_c"]
    assert len(catalogue.malformed) == 3
    assert "catalogue element 1" in catalogue.malformed[0]
    assert "'t_b'" in catalogue.malformed[1]
    assert "catalogue element 3" in catalogue.malformed[2]


async def test_list_trails_reads_derived_at_from_the_read_surface_condition():
    derived = trail_item(
        "t_b",
        condition={
            "status": "muddy",
            "reason": "22 mm of rain in the last 72 h on a dirt surface",
            "derived_at": "2026-08-10T06:00:05Z",
            "stale": False,
        },
    )
    catalogue = await catalogue_client(trail_item("t_a"), derived).list_trails()

    assert catalogue.trails[0].condition.derived_at is None
    assert catalogue.trails[1].condition.derived_at == datetime(
        2026, 8, 10, 6, 0, 5, tzinfo=timezone.utc
    )


async def test_an_unparseable_derived_at_makes_the_element_malformed():
    bad = trail_item("t_a", condition={"status": "good", "derived_at": "yesterday"})
    catalogue = await catalogue_client(bad, trail_item("t_b")).list_trails()

    assert [t.id for t in catalogue.trails] == ["t_b"]
    assert "'t_a'" in catalogue.malformed[0]


# -- contract section 9.2: the forecast surface --------------------------------


def forecast():
    from trailhead_worker.models import Forecast, ForecastDay

    return Forecast(
        retrieved_at=datetime(2026, 8, 10, 18, 0, tzinfo=timezone.utc),
        days=(
            ForecastDay(
                date=date(2026, 8, 11),
                precipitation_mm=10.8,
                precipitation_probability_max_pct=100,
                temperature_min_c=11.0,
                temperature_max_c=13.4,
                snowfall_cm=0.0,
            ),
        ),
    )


async def test_forecast_201_replaced_the_trails_forecast():
    client = client_for(lambda r: httpx.Response(201, json={"trail_id": "t_a"}))
    assert (
        await client.post_forecast("t_a", forecast()) is ForecastOutcome.REPLACED
    )


async def test_forecast_200_means_not_newer_and_nothing_changed():
    """Contract 9.2: an older retrieved_at, or a repeat, is 200."""
    client = client_for(lambda r: httpx.Response(200, json={"trail_id": "t_a"}))
    assert (
        await client.post_forecast("t_a", forecast()) is ForecastOutcome.NOT_NEWER
    )


async def test_forecast_404_with_the_contract_body_is_an_unknown_trail():
    client = client_for(lambda r: httpx.Response(404, json={"detail": "unknown trail"}))
    assert (
        await client.post_forecast("t_a", forecast()) is ForecastOutcome.UNKNOWN_TRAIL
    )


async def test_forecast_404_from_the_router_is_reported_as_a_missing_endpoint():
    client = client_for(lambda r: httpx.Response(404, json={"detail": "Not Found"}))
    assert (
        await client.post_forecast("t_a", forecast())
        is ForecastOutcome.NO_SUCH_ENDPOINT
    )


async def test_forecast_422_is_dropped_without_retrying(caplog):
    """A 422 here is a (w4) violation: the worker built a body the contract forbids."""
    attempts = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(422, json={"detail": "date is not after today"})

    client = client_for(handler)
    assert await client.post_forecast("t_a", forecast()) is ForecastOutcome.REJECTED
    assert len(attempts) == 1, "retrying a malformed body cannot help"


async def test_forecast_5xx_is_retried_and_then_succeeds():
    attempts = []

    def handler(request):
        attempts.append(request)
        if len(attempts) < 3:
            return httpx.Response(503)
        return httpx.Response(201, json={})

    client = client_for(handler)
    assert await client.post_forecast("t_a", forecast()) is ForecastOutcome.REPLACED
    assert len(attempts) == 3


async def test_persistent_5xx_on_a_forecast_gives_up_after_max_attempts():
    attempts = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(500)

    client = client_for(handler, max_attempts=3)
    assert await client.post_forecast("t_a", forecast()) is ForecastOutcome.FAILED
    assert len(attempts) == 3


async def test_the_forecast_url_matches_the_contract():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(201, json={})

    client = client_for(handler)
    await client.post_forecast("t_ridgeway", forecast())
    assert seen["url"] == "http://api.test/api/v1/trails/t_ridgeway/forecast"


async def test_the_posted_forecast_body_matches_the_contract():
    captured = {}

    def handler(request):
        captured.update(__import__("json").loads(request.content))
        return httpx.Response(201, json={})

    client = client_for(handler)
    await client.post_forecast("t_ridgeway", forecast())

    assert captured == {
        "retrieved_at": "2026-08-10T18:00:00Z",
        "days": [
            {
                "date": "2026-08-11",
                "precipitation_mm": 10.8,
                "precipitation_probability_max_pct": 100,
                "temperature_min_c": 11.0,
                "temperature_max_c": 13.4,
                "snowfall_cm": 0.0,
            }
        ],
    }


# -- N1 (Contract §10): the service credential on post_observation ------------


async def test_post_observation_sends_the_bearer_token_when_configured():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(201, json={})

    client = client_for(handler, service_token="test-token-not-a-secret")
    await client.post_observation("t_a", observation())
    assert seen["auth"] == "Bearer test-token-not-a-secret"


async def test_post_observation_sends_no_auth_header_when_no_token_configured():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(201, json={})

    client = client_for(handler)  # no service_token passed
    await client.post_observation("t_a", observation())
    assert seen["auth"] is None


async def test_401_is_unauthorized_and_is_never_retried():
    attempts = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(401, json={"detail": "missing or invalid credential"})

    client = client_for(handler, service_token="wrong-token")
    assert (
        await client.post_observation("t_a", observation())
        is PostOutcome.UNAUTHORIZED
    )
    assert len(attempts) == 1, "retrying the same bad credential cannot help"


async def test_401_with_no_token_configured_is_also_unauthorized():
    client = client_for(
        lambda r: httpx.Response(401, json={"detail": "missing or invalid credential"})
    )
    assert (
        await client.post_observation("t_a", observation())
        is PostOutcome.UNAUTHORIZED
    )


async def test_list_trails_sends_no_auth_header_reads_stay_open():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"trails": []})

    client = client_for(handler, service_token="test-token-not-a-secret")
    await client.list_trails()
    assert seen["auth"] is None, "N1 scopes only the two write routes; reads stay open"


# -- N4 (Contract §10, 2026-12-21): a 409 means the trail is archived ---------


async def test_409_is_archived_and_is_never_retried():
    attempts = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(409, json={"detail": "trail is archived"})

    client = client_for(handler)
    assert (
        await client.post_observation("t_a", observation()) is PostOutcome.ARCHIVED
    )
    assert len(attempts) == 1, "retrying cannot un-archive a trail"


async def test_409_is_archived_even_with_a_credential_configured():
    """Archival is independent of N1's auth check -- a correctly-authenticated
    request to an archived trail still gets 409, not 201."""
    client = client_for(
        lambda r: httpx.Response(409, json={"detail": "trail is archived"}),
        service_token="test-token-not-a-secret",
    )
    assert (
        await client.post_observation("t_a", observation()) is PostOutcome.ARCHIVED
    )
