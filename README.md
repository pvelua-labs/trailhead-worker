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

## Status

**Phase 1 ran end to end on 2026-09-15** against a live `trailhead-api` (API
`fea0dfb`, worker `694209e`). A trail created through `POST /api/v1/trails` was
picked up by the worker with nobody intervening, and derived `muddy` from real
weather within one poll interval. Both of the gaps this section used to
describe — ingest not deployed, and coordinates missing from the read
surface — are closed.

Each cycle the worker now also sends a **per-day forecast** (API Contract §9.2):
complete days only, tomorrow onward, unique UTC dates, at most 15. Asking
Open-Meteo for 16 days returns an all-null 16th row and today is excluded, so 14
days is the usual yield — 15 is a maximum, not an expectation. A failed forecast
post is dropped rather than buffered, because a forecast is a whole-body
replacement and replaying an old one could only move a trail's forecast
backwards.

**The two services' forecast halves ran together on 2026-09-17.** The worker
posted a 14-day forecast (`201`), the API derived a status per day and served
them back sorted by date, a newer `retrieved_at` replaced the held forecast, and
the trail's own `condition` was byte-identical either side of a forecast post —
a forecast never touches the current condition.

The contract, the design and the run evidence live in ENGRAM, not in this
repository.
