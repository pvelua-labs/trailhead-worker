"""Worker configuration. Cadence and provider are worker-private decisions."""

from __future__ import annotations

import os
from dataclasses import dataclass

# The System Design section 6 target: refresh every trail hourly. Missing it
# degrades freshness only.
DEFAULT_POLL_INTERVAL_SECONDS = 3600


@dataclass(frozen=True)
class Settings:
    api_base_url: str = "http://localhost:8000"
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS
    request_timeout_seconds: float = 15.0
    max_attempts: int = 4
    backoff_base_seconds: float = 1.0
    # N1 (Contract §10, agreed with the API builder): the credential for the
    # two authenticated write routes. Read from the environment only -- never
    # given a default, never logged, never written to a fixture. A worker
    # started with no credential configured sends no Authorization header and
    # gets the contract's 401, exactly as a wrong one would.
    service_token: str | None = None

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            api_base_url=os.getenv("TRAILHEAD_API_URL", cls.api_base_url),
            poll_interval_seconds=int(
                os.getenv("TRAILHEAD_POLL_INTERVAL", cls.poll_interval_seconds)
            ),
            request_timeout_seconds=float(
                os.getenv("TRAILHEAD_TIMEOUT", cls.request_timeout_seconds)
            ),
            service_token=os.getenv("TRAILHEAD_SERVICE_TOKEN") or None,
        )
