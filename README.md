# trailhead-worker

Polls a weather provider for each trail and posts observations to the Trailhead API.

The worker reports *facts about weather*. It never derives or sends a condition
`status` — the API owns the rules (API Contract §3). Ground truth for the design,
the contract and the working agreement lives in ENGRAM, not in this repository.

## Run

```sh
uv run python -m trailhead_worker.runner    # polling loop
uv run uvicorn trailhead_worker.health:app  # /health
uv run --extra dev pytest                   # tests
```

`TRAILHEAD_API_URL`, `TRAILHEAD_POLL_INTERVAL` (seconds, default 3600) and
`TRAILHEAD_TIMEOUT` configure it.

## Layout

| module | responsibility |
|---|---|
| `models.py` | the POST body, and the trail/reading shapes |
| `providers/` | the weather provider behind a narrow protocol |
| `api_client.py` | the ingest call and the contract's status-code matrix |
| `cycle.py` | one polling pass, buffering, degradation |
| `runner.py` | wiring and the interval loop |

## Not yet working end to end

Two things on the `trailhead-api` side gate a live cycle:

1. **Ingest is not deployed.** `POST /api/v1/trails/{id}/observations` returns the
   router's 404. The client tells that apart from the contract's "unknown trail"
   404 and raises the alarm rather than skipping quietly.
2. **Coordinates are not serialised.** `GET /api/v1/trails` omits `latitude` and
   `longitude`, which are the input to the weather call. A contract change has been
   proposed and is awaiting agreement.

Everything else is built and tested against fixtures, and works the moment those land.
