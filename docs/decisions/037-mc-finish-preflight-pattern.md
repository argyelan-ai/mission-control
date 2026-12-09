# ADR-037 — `mc finish` Preflight + Idempotency Pattern

**Status:** Accepted
**Date:** 2026-05-16
**Scope:** Agent CLI (mc-cli), Frontend/Agent-Workflow

_Translated from German 2026-12; content unchanged._

## Context

The `mc finish` command bundles two steps that an agent has to do at the end of a
task: a `comment_type=reflection` comment with the four
required sections (what was done / what worked / what was unclear / lesson for agent memory) **and** the status PATCH to
`done`/`review`. The previous implementation did this in exactly this
order:

```
POST /agent/.../comments  (reflection)        → 201
PATCH /agent/.../tasks/{id} status=done       → 422 "Checklist-Item(s) noch offen"
process exit 1
```

In the 2026-05-16 "DNA PDF Dokument" incident, the researcher posted **three** reflection comments
for the same task within 53 s: each `mc finish` attempt
successfully posted the comment, then the PATCH failed with 422 (open
checklist), the researcher saw exit 1, retried, and produced another
comment. On the third attempt it fell back to manual `python3
urllib.request` — without the `X-Dispatch-Attempt-Id` header — and additionally
triggered a `task.missing_dispatch_attempt_id` activity event.

The dupes permanently pollute the reflection audit trail (board_memory
+ agent lessons are filled from reflections) and mask the
actual failure path ("open checklist") behind a bare exit 1.

## Decision

`mc finish` gets a **preflight check** that probes via GET every backend gate that
the PATCH would check afterwards. Only when everything is
clean does the POST-PATCH sequence run. Plus a
**reflection idempotency** (5 min window, same agent) so that an
honest retry after a generic backend error does not land another
comment.

```python
def _cmd_finish(args, client, cfg):
    _validate_reflection(args.message)             # 4 required fields + length
    pre = _preflight_finish(client, cfg, target)
    if pre["skip_patch"]:                          # task already in target status
        return 0
    if pre["should_post_comment"]:                 # no recent reflection
        client.request("POST", ".../comments", body=…)
    try:
        return _patch_status(client, cfg, target)
    except Exception as exc:
        if pre["should_post_comment"]:
            print("# Reflexion gepostet, Status-PATCH fehlgeschlagen.\n"
                  "# Retry mit `mc done` / `mc review`", file=sys.stderr)
        raise
```

`_preflight_finish` checks:

1. **Is the status transition possible?** GET `/tasks/{id}/detail`. Only
   `in_progress` → `done`/`review` and `review` → `done` are valid.
   Other source statuses → fail fast with a clear message.
2. **Idempotency**: if the current status == target status → no-op, exit 0
   (no comment, no PATCH).
3. **Are all checklist items done/skipped?** GET `/tasks/{id}/checklist`. Pending
   items → error message with the first 3 item titles + "+N more" (`"+N weitere"` is the German runtime string).
4. **Recent self-reflection (5 min, same agent)?** GET
   `/tasks/{id}/comments`. If so → `should_post_comment=False`, only the
   PATCH is attempted. Another agent or older than 5 min → POST proceeds
   normally.

Plus a local validation:

5. **Literal `\n` detection**: if the reflection text contains the 2-character
   escape `\n` **and** has no real newlines, that is almost
   certainly the bash quoting bug
   (`mc finish "## … \n## …"` without `$'…'`). Fail fast with a help message
   showing `$'…'` and heredoc syntax.

## Alternatives

- **Atomic backend endpoint** (`POST /agent/.../tasks/{id}/finish` that
  does comment + status internally) → Rejected because another Claude session was actively working on the backend
  in the same repo in parallel (vault phases); the backend addition would have collided with its migrations + routers.
  Plus: the preflight in the CLI works against the **existing** backend API
  without a server deploy.
- **PATCH first, comment afterwards** → Rejected because the `enforce_-
  reflection` backend validation rejects the PATCH without a prior reflection with
  400.
- **No idempotency window** (every `mc finish` call posts) →
  Rejected because exactly that triggered the DNA PDF incident.
- **Status pre-check without checklist pre-check** (rely on backend 422) →
  Rejected because that is exactly the old behavior.

## Consequences

### Positive

- No more dupe reflections from retry loops — the comment only lands
  when the PATCH will (almost certainly) go through.
- Error messages now explain what to do instead of exit 1 (German runtime string; English: "1 checklist item(s) still open: 60ae6cdd (create PDF). First close all with `mc checklist done <id>`, then run `mc finish` again."):
  ``1 Checklist-Item(s) noch offen: 60ae6cdd (PDF erstellen). Erst alle mit `mc checklist done <id>` schliessen, dann `mc finish` erneut.`` <!-- lang-de-ok -->
- Idempotency: an honest retry after a generic 5xx does not swallow yet
  another comment.
- Literal-`\n` detection catches a recurring bash quoting bug
  before it lands in the database as an unreadable comment.
- Recovery hint on post-POST failure: the agent knows exactly which retry
  command to run (`mc done` vs `mc review`).
- The pattern is generic: any further CLI wrapper around a multi-step
  backend sequence (e.g. a hypothetical `mc release` with "tag → push →
  notification") can adopt the same structure.

### Negative

- 2-3 additional GET requests per `mc finish` (detail + checklist +
  comments). Negligible at today's load, but every preflight
  phase costs measurable wall-clock time in a watchdog stress test.
- A race between preflight and PATCH remains theoretically possible: if the operator adds a new checklist item in the
  UI between preflight and PATCH,
  422 still comes. The recovery hint guides through it, though, no dupe.
- Children integrity (backend rule `check_children_complete`) is **not**
  pre-checked, because no agent-scoped `/tasks/{id}/children` endpoint
  exists — backend 422 on parent tasks remains, the recovery hint shows
  retry with `mc done`.
- The 5-minute dedup window is a heuristic. If an agent (rarely)
  wants to post a LEGITIMATE second reflection within 5 min (e.g.
  after a re-open via the UI), it is skipped. Workaround: making the window overridable via CLI
  flag is not implemented.
- Constants (`_FINISH_ALLOWED_FROM`, status set, MIN_CHARS,
  REQUIRED_FIELDS) duplicate backend values — if the backend changes them,
  change them here too. Public contract.

## References

- Affected files:
  - `scripts/mc-cli/mc_cli/commands.py:159-300` (validate, preflight,
    helpers, new `_cmd_finish`)
- Commit: `a9acb9e3` — fix(mc-cli): preflight + idempotency for
  `mc finish` — no more dupe reflections
- Related ADRs: ADR-023 (reflection as audit lever + review policy),
  ADR-031 (Hermes hardening — poll claim, similar pattern for workers)
- Tests: `scripts/mc-cli/tests/test_finish_preflight.py` (19 cases),
  21/21 green
- Live-verified: 2026-05-16 12:21 UTC, researcher task "LLM Modelle für DGX Spark" (task title, German) <!-- lang-de-ok -->
  (358 s, 1 reflection posted cleanly vs 3 in the DNA PDF
  incident without the fix)
- Motivating incident: `db4905cb-a478-46f6-b3a2-ffe7ac14d248` ("DNA
  PDF Dokument"), 3 reflections in 53 s, 1× `task.missing_dispatch_-
  attempt_id` event
