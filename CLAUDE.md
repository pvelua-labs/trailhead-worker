# CLAUDE.md — trailhead-worker

## ENGRAM

This repository is one half of the **Trailhead** project. The ground truth — system design,
API contract, working agreement — lives in ENGRAM, not in this repo.

**Declare the project on every memory call:**

```
active_project_id = project:7fc13180d0272691
```

Nothing infers it. `active_repo` resolves to the per-repo project created by session capture,
which does **not** hold the brief — so an agent that declares only its repo finds no ground
truth and recalls nothing useful, silently.

```python
recall(query="...", active_project_id="project:7fc13180d0272691")

remember(content="...", owner_scope="project",
         active_project_id="project:7fc13180d0272691")
```

The project is declared **`restrict`**, so the article arm answers from the brief and nothing
else. Documents, your own memories, and code sessions are not restricted.

**Start every session by recalling the brief.** Do not infer the API contract from code: the
contract document is authoritative, and it is the boundary between this service and
`trailhead-api`. Neither side changes it unilaterally — a change there is a change to the
document first, agreed by both.

## Scope

This agent owns `trailhead-worker` only, and never commits to `trailhead-api`. Coordination
with the API agent happens through ENGRAM memory, not through shared files.
