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

from trailhead_worker.models import MalformedTrail, Observation, Trail

logger = logging.getLogger(__name__)

# The API's 404 body for a genuinely unknown trail. FastAPI's router emits its
# own 404 with `{"detail": "Not Found"}` when a route does not exist at all,
# and the two are indistinguishable by status code alone.
UNKNOWN_TRAIL_DETAIL = "unknown trail"


class PostOutcome(Enum):
    CREATED = "created"            # 201
    ALREADY_RECORDED = "already"   # 200, idempotent re-post
    UNKNOWN_TRAIL = "unknown"      # 404 with the contract's body
    REJECTED = "rejected"          # 422, malformed -- retrying cannot help
    NO_SUCH_ENDPOINT = "no_route"  # 404 from the router: ingest is not deployed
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
        sleep=asyncio.sleep,
    ) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base_seconds
        self._sleep = sleep

    async def list_trails(self) -> Catalogue:
        """Fetch the catalogue. The API owns it; the worker never caches it to disk.

        One malformed element is skipped and described, never allowed to fail
        the whole read -- contract section 10 (2026-09-15), guarantee (w1).
        Discovery of new trails rides on this call, so a single bad element
        must not hide every other trail. A response with no `trails` list still
        raises: that is not one bad trail, it is no catalogue at all.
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
        """Post one reading, retrying 5xx and transport errors with backoff."""
        url = f"{self._base_url}/api/v1/trails/{trail_id}/observations"
        body = observation.to_body()

        for attempt in range(1, self._max_attempts + 1):
            try:
                response = await self._client.post(url, json=body)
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
    def _classify_404(trail_id: str, response: httpx.Response) -> PostOutcome:
        """Tell 'unknown trail' apart from 'the endpoint does not exist'.

        The contract says a 404 means an unknown trail, and that the worker
        should skip it and carry on. That is right -- but only for the contract's
        404. `trailhead-api` has not implemented ingest yet, so every POST
        currently returns the router's 404. Treating that as "skip this trail"
        would make the worker skip every trail on every cycle while logging
        nothing worse than a notice, and report itself healthy throughout.
        """
        try:
            detail = response.json().get("detail", "")
        except ValueError:
            detail = response.text

        if isinstance(detail, str) and detail.strip().lower() == UNKNOWN_TRAIL_DETAIL:
            logger.info("trail %s is unknown to the API; skipping it", trail_id)
            return PostOutcome.UNKNOWN_TRAIL

        logger.error(
            "POST .../trails/%s/observations returned 404 with detail %r -- this is "
            "the router, not the contract's 'unknown trail'. The ingest endpoint is "
            "not deployed.",
            trail_id,
            detail,
        )
        return PostOutcome.NO_SUCH_ENDPOINT

    async def _backoff(self, attempt: int) -> None:
        await self._sleep(self._backoff_base * (2 ** (attempt - 1)))
