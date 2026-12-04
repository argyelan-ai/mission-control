# ADR-050: Repos Registry — first-class repo model with per-repo working rules

**Status:** Accepted (2026-07-04)

_Translated from German 2026-12; content unchanged._

## Context

GitHub repos were previously not a concept of their own in MC, just two string fields
on `Project` (`github_repo_url`, `github_repo_name`, migration 0019). Consequences:

- **No management view.** Repos appeared only indirectly in the task form
  (via project selection). No place to view, import or archive them.
- **No per-repo working rules.** Different projects/codebases have
  different conventions (test commands, branch policy, style) — there was
  no place for them; rules existed only per agent (`rules_md`) or as
  board bools.
- **No reuse.** Two projects in the same repo meant
  duplicated strings without a consistency guarantee.
- **Latent bug:** `init-repo` stored `github_repo_name = "mc-{slug}"`
  WITHOUT the owner prefix — but all `gh --repo {name}` and
  `gh api repos/{name}/...` calls (PR merge, branch list) need
  `owner/name`.

## Decision

New model **`Repo`** (`repos` table, `models/repo.py`, migration 0137):
`full_name` (unique, canonical `owner/name`), `url`, `default_branch`,
`description`, **`rules_md`**, `visibility`, `is_active`, `source`
(`mc`|`imported`), `last_synced_at`. `Project` gets a `repo_id` FK.

**Compatibility contract:** The legacy fields `github_repo_url`/`_name`
remain the read path of all clone/PR/merge flows and are synced from the repo row on
linking/unlinking
(`services/repo_registry.apply_repo_link`/`clear_repo_link`). As a result,
`task_context_builder`, `cli_bridge_runner`, `agent_git`, `task_lifecycle`
stay unchanged.

**Rules injection:** `task_context_builder._load_dispatch_context` resolves the
project's repo (`repo_id`, fallback legacy `full_name` match) and
stashes `rules_md` on the `DispatchContext`; `dispatch_message_builder` appends
it as a section `"Repository-Arbeitsregeln (owner/name) — BINDEND"` (German runtime string; "Repository working rules (owner/name) — BINDING") to the
git section of the worker directive. Best-effort — no rules lookup failure
ever breaks a dispatch.

**API** (`routers/repos.py`, `/api/v1/repos`, user auth): list/get/patch,
`POST /repos` (import of an existing GitHub repo via `gh repo view`),
`GET /repos/import-candidates` (`gh repo list` minus already registered,
minus archived), `POST /{id}/sync`, `POST /{id}/link-project` +
`DELETE /{id}/link-project/{pid}`, `DELETE /{id}` (409 while projects are
linked; **NEVER deletes on GitHub**).

**Backfill (0137):** existing `projects.github_repo_name` values are turned
distinct into repo rows; names without `/` are normalized with `GITHUB_OWNER`.
Since then, `init-repo` creates the repo row + link and writes the canonical
`owner/name` (bugfix).

**Frontend:** new page `/repos` (list, detail with rules editor,
import dialog, link/unlink, sync, archive) + sidebar entry.

## Alternatives

1. **`project_config` JSON for rules** (no new model): minimally invasive,
   but rules would stay duplicated per project, no management view, no
   reuse — does not solve Mark's core concern. Rejected.
2. **Repo rules in `agent.rules_md`**: wrong axis — rules belong to the
   codebase, not to the agent. Rejected.
3. **Hard migration to `repo_id` (drop legacy fields):** cleaner
   end state, but large blast radius (8+ consumers) for zero
   user benefit right now. Postponed; legacy fields can be dropped in a later
   phase once all read paths have been switched to `repo_id`.

## Consequences

- Repos are manageable and shareable; rules flow automatically into every
  dispatch in the repo concerned.
- Two truths (repo row + legacy strings) — deliberate, with the sync contract in
  exactly one place (`repo_registry`). Drift is possible if someone writes the
  legacy fields directly; new code paths MUST go through
  `apply_repo_link`.
- The `gh` CLI remains the only GitHub integration (no new HTTP client).
