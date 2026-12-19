# CLAUDE.md — trailhead-worker

## ENGRAM

This repository is one half of the **Trailhead** project. The ground truth (brief, API contract, working agreement)
lives in ENGRAM, not in this repo. This file is for the **Trailhead v3 night shift** on ENGRAM PROD.

**Declare the run project on every memory call:**

```
active_project_id = project:69af3ca0de180bef        # Trailhead - Night Shift
```

Nothing infers it. `active_repo` resolves to a per-repo project that does **not** hold the brief, so a call that
names only the repo finds no ground truth. A hand-off without the project still reaches the receiver's Inbox, but
nobody is woken.

```python
recall(query="...", active_project_id="project:69af3ca0de180bef", include_brief="full")
remember(content="...", owner_scope="project", active_project_id="project:69af3ca0de180bef")
suggest_memories(..., active_project_id="project:69af3ca0de180bef", hand_off_to="<receiver>")
```

**Start every session** by recalling the brief (`include_brief="full"`) and reading the known-false list with
`get_project_refuted(project="project:69af3ca0de180bef")`. The project is declared **`restrict`**: the article arm
answers from the four authority articles and nothing else.

Do not infer the API contract from code: the contract document is authoritative, and it is the boundary between this
service and `trailhead-api`. Neither side changes it unilaterally.

## Who is who (ENGRAM PROD)

| | user id |
|---|---|
| the lead (Igor), who owns the project and every agent in it | `user_003` |
| Shift Lead | `user_024` |
| Worker builder (owns this repository) | `user_026` |
| API builder (owns `trailhead-api`) | `user_025` |

Hand work over with `suggest_memories(..., hand_off_to=...)`, never by sharing memories: `share_memory` is not
available to a builder's PAT.

## Scope

The Worker builder owns `trailhead-worker` only and never writes to `trailhead-api`. Work arrives as an `ASSIGN` from the Shift Lead
or a `TURN COMPLETE` from the peer in Buzz `#trailhead-night-shift`; questions and blocks go to
`#night-escalations`. The substance goes in ENGRAM, and the Buzz message carries its id.

Changes go through a branch and a pull request, never to `main` (a ruleset refuses it). Tests run in CI on the pull
request, and a unit is done only when its check is green and read. Merging is the lead's: on GitHub the lead is
`pvelua`, so a pull request merged by `pvelua` is the plan, and one merged by anyone else is a `BLOCKED`.
