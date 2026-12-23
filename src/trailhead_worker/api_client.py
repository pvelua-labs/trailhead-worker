"""Client for the Trailhead API.

Every status code here comes from the API Contract, section 2. The worker does
not invent behaviour for codes the contract does not mention -- anything
unrecognised is treated as retryable, because dropping an observation is the
one outcome that loses data.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from enum import Enum

import httpx

from trailhead_worker.models import Forecast, MalformedTrail, Observation, Trail

logger = logging.getLogger(__name__)

# The API's 404 body for a genuinely unknown trail. FastAPI's router emits its
# own 404 with `{"detail": "Not Found"}` when a route does not exist at all,
# and the two are indistinguishable by status code alone.
UNKNOWN_TRAIL_DETAIL = "unknown trail"

# N4 (Contract §10, 2026-12-21): the API's 409 body for an observation posted
# to an archived trail.
ARCHIVED_TRAIL_DETAIL = "trail is archived"


class PostOutcome(Enum):
    CREATED = "created"            # 201
    ALREADY_RECORDED = "already"   # 200, idempotent re-post
    UNKNOWN_TRAIL = "unknown"      # 404 with the contract's body
    REJECTED = "rejected"          # 422, malformed -- retrying cannot help
    UNAUTHORIZED = "unauthorized"  # 401, missing or wrong credential (N1) -- retrying cannot help
    ARCHIVED = "archived"          # 409, trail archived mid-cycle (N4) -- retrying cannot help
    NO_SUCH_ENDPOINT = "no_route"  # 404 from the router: ingest is not deployed
    FAILED = "failed"              # 5xx or transport, after retries


class ForecastOutcome(Enum):
    """Contract section 9.2's status codes for a forecast post."""

    REPLACED = "replaced"          # 201, newer: replaced the trail's forecast
    NOT_NEWER = "not_newer"        # 200, not newer or a repeat: changed nothing
    UNKNOWN_TRAIL = "unknown"      # 404 with the contract's body
    REJECTED = "rejected"          # 422, a (w4) violation -- a worker bug
    NO_SUCH_ENDPOINT = "no_route"  # 404 from the router: not deployed
    FAILED = "failed"              # 5xx or transport, after retries


@dataclass(frozen=True)
class Catalogue:
    """One read of `GET /api/v1/trails`: the usable trails, and what was skipped."""

    trails: list[Trail]
    malformed: list[str]


class TrailheadClient:
    def __init__(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        *,
        max_attempts: int = 4,
        backoff_base_seconds: float = 1.0,
        service_token: str | None = None,
        sleep=asyncio.sleep,
    ) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base_seconds
        # N1 (Contract §10): the credential for the authenticated write
        # routes only. Reads (list_trails) stay open and never send this.
        self._service_token = service_token
        self._sleep = sleep

    def _auth_headers(self) -> dict[str, str]:
        if not self._service_token:
            return {}
        return {"Authorization": f"Bearer {self._service_token}"}

    async def list_trails(self) -> Catalogue:
        """Fetch the catalogue. The API owns it; the worker never caches it to disk.

        One malformed element is skipped and described, never allowed to fail
        the whole read -- contract section 10 (2026-09-15), guarantee (w1).
        Discovery of new trails rides on this call, so a single bad element
        must not hide every other trail. A response with no `trails` list still
        raises: that is not one bad trail, it is no catalogue at all.

        N1: this is a read. It stays open and sends no credential.

        N4, as reworked 2026-12-23 (Brief §3/N4; Contract §13 corrected to
        match): sends no `include_archived` param, so the API's default now
        applies -- and the default is INCLUSION. An archived trail is
        therefore served here same as any other, flagged `archived: true`
        (see `Trail.archived`), until it is explicitly deleted rather than
        archived. Discovery (this call) no longer does the work of stopping a
        poll on its own: `PollingCycle` reads the flag on each row and skips
        polling it explicitly. Before this rework the API excluded an archived
        trail by default and the worker needed no logic of its own; that is no
        longer the shape -- see `PollingCycle._poll_trail`.
        """
        response = await self._client.get(f"{self._base_url}/api/v1/trails")
        response.raise_for_status()

        trails: list[Trail] = []
        malformed: list[str] = []
        for position, item in enumerate(response.json()["trails"]):
            try:
                trails.append(Trail.from_api(item))
            except MalformedTrail as exc:
                where = (
                    f"trail {exc.trail_id!r}"
                    if exc.trail_id
                    else f"catalogue element {position}"
                )
                malformed.append(f"{where} is malformed and was skipped: {exc.reason}")
        return Catalogue(trails=trails, malformed=malformed)

    async def post_observation(
        self, trail_id: str, observation: Observation
    ) -> PostOutcome:
        """Post one reading, retrying 5xx and transport errors with backoff.

        N1 (Contract §10): sends the service credential as a bearer token.
        A 401 (missing or wrong credential) is never retried -- the same
        reasoning as 422: retrying cannot change what credential was sent,
        and the failure is loud (ERROR) rather than a silently-dropped
        reading, because an expired credential otherwise looks exactly like a
        healthy all-skipped cycle.

        N4 (Contract §10): a 409 means the trail was archived, possibly after
        this cycle's listing already fetched weather for it -- the ordinary
        case being a trail archived between this cycle's listing and this
        post, since `PollingCycle` now skips a trail already flagged archived
        at listing time and never reaches this call for it. Also never
        retried -- the trail's state is what refuses the write, not anything
        about the request -- but logged at INFO rather than ERROR: once
        archived, this is the expected steady state for any observation still
        in flight, not a fault needing attention.
        """
        url = f"{self._base_url}/api/v1/trails/{trail_id}/observations"
        body = observation.to_body()
        headers = self._auth_headers()

        for attempt in range(1, self._max_attempts + 1):
            try:
                response = await self._client.post(url, json=body, headers=headers)
            except httpx.HTTPError as exc:
                if attempt == self._max_attempts:
                    logger.warning("post to %s failed after retries: %s", trail_id, exc)
                    return PostOutcome.FAILED
                await self._backoff(attempt)
                continue

            outcome = self._classify(trail_id, response)
            if outcome is not None:
                return outcome

            # 5xx: the contract says retry with backoff.
            if attempt == self._max_attempts:
                logger.warning(
                    "post to %s still failing with %s after %d attempts",
                    trail_id,
                    response.status_code,
                    attempt,
                )
                return PostOutcome.FAILED
            await self._backoff(attempt)

        return PostOutcome.FAILED

    def _classify(self, trail_id: str, response: httpx.Response) -> PostOutcome | None:
        """Map a response to an outcome, or None if it should be retried."""
        code = response.status_code

        if code == 201:
            return PostOutcome.CREATED
        if code == 200:
            # (trail_id, observed_at) already recorded. Expected whenever a
            # retry succeeds after a response we never saw.
            return PostOutcome.ALREADY_RECORDED
        if code == 401:
            logger.error(
                "API rejected the credential posting %s -- missing or wrong "
                "service token. Not retrying; this reading is dropped until "
                "the credential is fixed: %s",
                trail_id,
                response.text[:500],
            )
            return PostOutcome.UNAUTHORIZED
        if code == 409:
            logger.info(
                "trail %s was archived; dropping this observation: %s",
                trail_id,
                response.text[:500],
            )
            return PostOutcome.ARCHIVED
        if code == 404:
            return self._classify_404(trail_id, response)
        if code == 422:
            logger.error(
                "API rejected the body for %s as malformed; dropping it: %s",
                trail_id,
                response.text[:500],
            )
            return PostOutcome.REJECTED
        if 500 <= code < 600:
            return None  # retry
        logger.warning("unexpected %s from the API for %s", code, trail_id)
        return None  # retry: unknown codes are not a reason to lose the reading

    @staticmethod
    def _detail(response: httpx.Response) -> object:
        """The body's `detail`, or the raw text when the body is not JSON."""
        try:
            return response.json().get("detail", "")
        except ValueError:
            return response.text

    @classmethod
    def _is_unknown_trail(cls, response: httpx.Response) -> bool:
        detail = cls._detail(response)
        return isinstance(detail, str) and detail.strip().lower() == UNKNOWN_TRAIL_DETAIL

    @classmethod
    def _classify_404(cls, trail_id: str, response: httpx.Response) -> PostOutcome:
        """Tell 'unknown trail' apart from 'the endpoint does not exist'.

        The contract says a 404 means an unknown trail, and that the worker
        should skip it and carry on. That is right -- but only for the contract's
        404. A 404 from the router instead means the endpoint is not deployed,
        and treating that as "skip this trail" would make the worker skip every
        trail on every cycle while logging nothing worse than a notice, and
        report itself healthy throughout.
        """
        if cls._is_unknown_trail(response):
            logger.info("trail %s is unknown to the API; skipping it", trail_id)
            return PostOutcome.UNKNOWN_TRAIL

        logger.error(
            "POST .../trails/%s/observations returned 404 with detail %r -- this is "
            "the router, not the contract's 'unknown trail'. The ingest endpoint is "
            "not deployed.",
            trail_id,
            cls._detail(response),
        )
        return PostOutcome.NO_SUCH_ENDPOINT

    async def post_forecast(self, trail_id: str, forecast: Forecast) -> ForecastOutcome:
        """Post one whole forecast, retrying 5xx and transport errors.

        Contract section 9.2. The body replaces the trail's whole forecast when
        its `retrieved_at` is newer than the one held, so a retry is safe: the
        same body posted twice is a duplicate and changes nothing.

        The caller must NOT buffer a failure for a later cycle -- see (w3) in
        section 10. Retrying *this* body within the call is fine; replaying it a
        cycle later is not, because by then a newer forecast may have landed.

        N1 (Contract §10) does not cover this route: the forecast surface is
        unauthenticated in this revision, by agreement with the API builder.
        No credential is sent here. N4 likewise does not cover this route --
        archival checks are not applied to forecast ingest in this revision.
        """
        url = f"{self._base_url}/api/v1/trails/{trail_id}/forecast"
        body = forecast.to_body()

        for attempt in range(1, self._max_attempts + 1):
            try:
                response = await self._client.post(url, json=body)
            except httpx.HTTPError as exc:
                if attempt == self._max_attempts:
                    logger.warning(
                        "forecast post for %s failed after retries: %s", trail_id, exc
                    )
                    return ForecastOutcome.FAILED
                await self._backoff(attempt)
                continue

            outcome = self._classify_forecast(trail_id, response)
            if outcome is not None:
                return outcome

            if attempt == self._max_attempts:
                logger.warning(
                    "forecast post for %s still failing with %s after %d attempts",
                    trail_id,
                    response.status_code,
                    attempt,
                )
                return ForecastOutcome.FAILED
            await self._backoff(attempt)

        return ForecastOutcome.FAILED

    @classmethod
    def _classify_forecast(
        cls, trail_id: str, response: httpx.Response
    ) -> ForecastOutcome | None:
        """Map a forecast response to an outcome, or None if it should be retried."""
        code = response.status_code

        if code == 201:
            return ForecastOutcome.REPLACED
        if code == 200:
            # Not newer than the forecast held, or a repeat of it. Expected
            # whenever a retry succeeds after a response we never saw.
            return ForecastOutcome.NOT_NEWER
        if code == 404:
            if cls._is_unknown_trail(response):
                logger.info("trail %s is unknown to the API; skipping it", trail_id)
                return ForecastOutcome.UNKNOWN_TRAIL
            logger.error(
                "POST .../trails/%s/forecast returned 404 with detail %r -- this is "
                "the router, not the contract's 'unknown trail'. The forecast "
                "endpoint is not deployed.",
                trail_id,
                cls._detail(response),
            )
            return ForecastOutcome.NO_SUCH_ENDPOINT
        if code == 422:
            # Every 422 here is a (w4) violation: the worker built a body the
            # contract forbids. Loud, because the API should never have to be
            # the thing that catches it.
            logger.error(
                "the API rejected the forecast for %s as malformed -- this is a "
                "worker bug under (w4), not a server problem: %s",
                trail_id,
                response.text[:500],
            )
            return ForecastOutcome.REJECTED
        if 500 <= code < 600:
            return None  # retry
        logger.warning(
            "unexpected %s from the forecast endpoint for %s", code, trail_id
        )
        return None  # retry

    async def _backoff(self, attempt: int) -> None:
        await self._sleep(self._backoff_base * (2 ** (attempt - 1)))
