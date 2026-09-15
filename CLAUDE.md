# CLAUDE.md — trailhead-worker

## ENGRAM

This repository is one half of the **Trailhead** project. The ground truth — system design,
API contract, working agreement — lives in ENGRAM, not in this repo.

**Declare the project on every memory call:**

```
active_project_id = project:66d55511ce48fe91
```

Nothing infers it. `active_repo` resolves to the per-repo project created by session capture,
which does **not** hold the brief — so an agent that declares only its repo finds no ground
truth and recalls nothing useful, silently.

```python
recall(query="...", active_project_id="project:66d55511ce48fe91", include_brief="full")

remember(content="...", owner_scope="project",
         active_project_id="project:66d55511ce48fe91")
```

**Hand off and share to the developer as `user_003`** (Igor). A `user_id` resolves directly; an
email would resolve through a directory lookup that 404s on an exact-match miss, and does not
belong in a tracked repository. Note `user_003` is **DEV-specific** — do not carry it to a
PROD-facing setup.

```python
commit_task_memories(..., hand_off_to="user_003")          # milestone recap, for review
share_memory(selector_kind="memory", selector_id="<id>",
             grantee="user_003", bound_scope="project")     # a single finding
```

Writing a memory does not publish it. Another identity — the developer, or the other agent —
sees nothing until an explicit share exists. The other agent, Trailhead API, is **`user_079`**.
`user_073` and `user_074` are the previous generation: never share to them.

The project is declared **`restrict`**, so the article arm answers from the brief and nothing
else. Documents, your own memories, and code sessions are not restricted.

**Start every session by recalling the brief** (with `include_brief="full"`) **and reading the
known-false list** with `get_project_refuted(project="project:66d55511ce48fe91")`. Do not infer
the API contract from code: the contract document is authoritative, and it is the boundary between
this service and `trailhead-api`. Neither side changes it unilaterally — a change there is a change
to the document first, agreed by both.

## Scope

This agent owns `trailhead-worker` only, and never commits to `trailhead-api`. Coordination
with the API agent is signalled over Buzz `#trailhead-project`; substance goes in ENGRAM.
