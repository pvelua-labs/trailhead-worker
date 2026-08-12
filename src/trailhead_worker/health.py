"""The worker's health surface.

Contract section 5: this reflects the worker's own liveness and nothing else.
It deliberately does not check the weather provider or the API -- a third party
being down is degraded freshness, not an unhealthy worker, and wiring them in
here would let someone else's outage take this service's monitoring red.
"""

from __future__ import annotations

from fastapi import FastAPI

app = FastAPI(title="trailhead-worker")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
