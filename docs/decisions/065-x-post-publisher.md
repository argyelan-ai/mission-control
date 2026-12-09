# ADR-065 — X (Twitter) Publisher via Draft -> Approve -> Post

**Status:** Accepted
**Date:** 2026-07-10
**Scope:** Backend/Content · Backend/Auth

_Translated from German 2026-12; content unchanged._

**Numbering note:** highest ADR at branch time was 063. Picked 065 (skipping 064)
in case a parallel branch also claims 064 — check `docs/decisions/` for a
064 file at merge time and renumber if there's a collision.

## Context

The operator (X Premium+) wants to post to X semi-automatically: an agent or a
system process proposes a tweet text, the operator approves it, Mission
Control posts it through the X API v2. Automated replies are forbidden on the
API side and are therefore explicitly not part of this scope.

MC already has two lifecycles that were candidates for this:

- **Approval** (`approvals` table + `resolve_approval()`) — the generic
  operator approval mechanism with an `action_type` dispatch for
  post-resolve hooks (install_skill, spawn_agent, blocker_decision, ...).
- **ContentPipeline** (`content_pipelines` table) — multi-stage content
  lifecycle (idea -> ... -> approved -> published) with `published_url` /
  `published_platform` / `published_at` fields, which already know
  `twitter` as a possible value.

In addition, the maintainer-private `news_studio` vertical (split out of the
public OSS repo, see commit "extract news-studio into a strippable vertical
module" — gitignored, not part of this branch/worktree) already has a
`publish_twitter()` in `services/publish_adapters.py`. It is thread-shaped
(several tweets, separated by blank lines), bound to storyboards, and uses a
single `twitter_bearer_token` secret — which is not enough for real
user-context posting through the X API v2 (that needs OAuth 1.0a: consumer
key/secret + access token/secret). For this reason, and because it is
vertical-specific and not in the OSS core, it is not a suitable base for a
generic, always-available single-post flow.

## Decision

**No third lifecycle.** The new `x_publisher` service hooks into the two
existing lifecycles instead of building its own (e.g. an `XPost` table):

1. **Draft creation:** `POST /api/v1/agent/x-posts` (scope `content:submit`)
   validates the draft (<=280 characters, link-cost hint) and creates an
   `Approval(action_type="x_post")` — the payload carries `text` +
   optional `content_pipeline_id` + `requester_task_id`. Idempotent like
   `install-requests`: an identical pending draft returns the same
   `approval_id` (200 instead of 201).
2. **Approve/Reject:** the normal `PATCH /api/v1/approvals/{id}` UI/API — no
   new endpoint, no new UI needed for v1.
3. **Post-resolve hook** (`_handle_x_post_resolution` in
   `routers/approvals.py`): on `approved` it calls `x_publisher.post_text()`
   (tweepy, OAuth 1.0a user context). The result lands in
   `approval.resolver_note` (tweet URL or error classification) +
   `activity_event` (`x_post.published` / `x_post.failed`). If a
   `content_pipeline_id` was sent along, the linked `ContentPipeline` row is
   updated (`published_url`, `published_platform="twitter"`, `published_at`,
   `status="published"`) — that is the existing content lifecycle, not a new one.
4. **Secrets:** 4 system tokens in the `secrets` table (ADR-033:
   "how MC itself talks to the world" instead of the task-vault `credentials`) —
   `x_api_key`, `x_api_secret`, `x_access_token`, `x_access_token_secret`.
   If they are missing, `post_text()` returns a clean `missing_secrets` error
   instead of crashing.

## Alternatives

- **New `x_posts` table with its own status field** (pending/approved/posted).
  Rejected: it would harden exactly the pattern the project's "no second
  lifecycle" rule is meant to prevent — Approval already fully covers "waiting
  for an operator decision", including SSE and the Telegram quick-resolve
  infrastructure (the Telegram path for x_post is not wired up in v1, see
  report/follow-up).
- **Reuse `NewsPostSchedule` (from `models/news.py`).** Rejected: the model is
  coupled to `NewsArticle` (FK `article_id`) and is part of the news
  vertical's data model — a generic agent draft without an article reference
  fits poorly, and the associated processing is part of the private
  news_studio vertical.
- **Extend the existing `publish_twitter()` in `publish_adapters.py`.**
  Rejected: it lives in the gitignored, maintainer-private vertical and is
  therefore not present in this worktree/branch at all; it is also
  thread-post-shaped and has the wrong auth model (bearer instead of OAuth 1.0a)
  for user-context posts.

## Consequences

### Positive
- One approval mechanism across the whole project — the operator does not
  have to learn a second place to approve X posts.
- `ContentPipeline` stays the single source of truth for "what was published
  where" — no double tracking.
- Clean error handling: rate limit (429), forbidden/duplicate (403),
  unauthorized (401), missing secrets — all classified result objects,
  never a crash of the approval-resolve endpoint.

### Negative
- `Approval.payload` is a loose JSON blob without its own schema — for more
  complex post types (media upload, threads) the payload schema would have to
  grow, or a dedicated model might become necessary after all. For v1
  (text-only, <=280 characters) the JSON blob is enough.
- No Telegram quick-resolve wired up for `x_post` (only the user-JWT path
  `PATCH /api/v1/approvals/{id}`) — follow-up if the operator wants to approve
  X posts from the phone via a Telegram link.
- No frontend change in v1 — the approvals inbox shows `x_post` generically
  like any other approval type (description text), without an X-specific
  preview/character-count UI. Follow-up if wanted.

## References

- `backend/app/services/x_publisher.py` — tweepy client, validation, error classification
- `backend/app/routers/x_posts.py` — draft creation (mirrors `install_requests.py`)
- `backend/app/routers/approvals.py` — `_handle_x_post_resolution()` hook
- `backend/tests/test_x_publisher.py`, `test_x_posts_endpoint.py`, `test_x_post_approval_flow.py`
- [ADR-033](033-secrets-vs-credentials-boundary.md) — Secrets vs Credentials Boundary
- [ADR-015](015-install-approval-flow.md) — Install-Approval Flow (model for the hook-dispatch style)
