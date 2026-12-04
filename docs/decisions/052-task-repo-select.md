# ADR-052: Unified Repo Selection in the Task Form (Registry Instead of Toggle)

**Status:** Accepted (2026-07-04) · Complements ADR-050

_Translated from German 2026-12; content unchanged._

## Context

After ADR-050, the repo registry existed (`/repos`, rules, import), but the
task form still lived in the old world — three duplications:

1. Ad-hoc: the binary `use_separate_repo` toggle created a fresh throwaway repo
   per task, bypassing the registry (shadow repos without rules).
2. Project without a repo: only "create repo" (new `mc-…`), no linking
   of an existing registry repo.
3. No indication in the form whether working rules are active.

## Decision

**One canonical repo selection from the registry, everywhere:**

- **`tasks.repo_id`** (migration 0139, nullable FK): explicitly chosen
  registry repo for ad-hoc jobs. **Precedence rule:** task repo (explicit)
  > project repo > mc-workspace. Applies to the workspace clone
  (`setup_git_workspace_for_dispatch`, new first branch; an error blocks the
  task as with the project repo) AND rule injection
  (`repo_registry.get_repo_rules_for_task` — an explicit repo without rules
  deliberately does NOT inherit the project rules).
- **`POST /repos/new`**: the only way to create a new repo from the form
  — creates it privately under GITHUB_OWNER, makes the initial commit
  (an empty repo would have no `main` for the clone path) and registers it.
- **`use_separate_repo` is deprecated** (API compat remains): the path
  now registers its throwaway repo in the registry and sets
  `task.repo_id` — no more shadow repos. The UI no longer offers the toggle.
- **`git-info`** returns `repo_id` + `has_rules` → rules badge in the form.
- Form: ad-hoc repo select (No repo default | registry | + New), project
  without a repo additionally "Link existing repo" (link endpoint from ADR-050).

## Alternatives

- Keep the toggle + registry select next to it: rejected — exactly the
  duplication that Mark wants gone.
- Forbid `repo_id` on project tasks (400): rejected — board-default
  projects set `project_id` implicitly; a clear precedence rule is more robust.

## Consequences

- Every repo in which agents work is visible on `/repos` and can
  carry rules — including ad-hoc work.
- The `mc-workspace` fallback stays unchanged for "No repo" tasks.
- The agent API (`AgentTaskCreate`) does not know `repo_id` yet — L2 if needed.
