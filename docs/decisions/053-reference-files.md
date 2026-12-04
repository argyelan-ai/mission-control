# ADR-053: Reference files for tasks & projects

**Status:** Accepted (2026-07-04)

_Translated from German 2026-12; content unchanged._

## Context

Tasks had references only as URLs + free text (`reference_urls`,
`reference_notes`, migration 0046). Mark wants to give example/asset **files**
(layout screenshot, example CSV, spec PDF) that agents use directly.
Existing building blocks: knowledge attachment upload as a pattern
(`memory.upload_attachment`), the files root system, and the 1:1 `~/.mc` mount
(backend and agent containers see identical absolute paths).

## Decision

- **Table `reference_files`** (migration 0140): exactly one of
  `task_id`/`project_id` set; `rel_path` relative to the new files root
  **`references`** (`~/.mc/references/{task|project}/{id}/{sha16}-{name}`).
  The root is browsable, but NOT deletable in the files browser — deletion runs
  exclusively via the references API (row + file atomically).
- **API `/api/v1/references`**: upload (multipart, MIME allowlist of 14 types,
  25 MB, max 20 per entity, traversal guard on the raw multipart name as in
  the knowledge pattern), list (the task list includes inherited
  project references with an `inherited` flag), download (auth-gated,
  `Content-Disposition: attachment`), delete.
- **Dispatch injection:** `task_context_builder` loads own + inherited
  references → `ctx.reference_files_context`; `dispatch_message_builder`
  renders the section "Reference files (uploaded by the operator)" with
  **absolute `~/.mc` paths** — agents read the files directly from the
  mounted filesystem, no agent API endpoint needed. Cap of 15 files in the
  brief (the rest via /files).
- **Cascades:** both task delete endpoints + project delete (incl. the project tasks
  deleted via bulk SQL) clean up rows + files
  (`services/reference_cleanup`).
- **UI:** the task form stages files and uploads after the create;
  task detail with a references section (inherited ones marked); project references
  via a dialog on the project group header of the tasks page.

## Alternatives

- **Reuse of the `attachments` root** (knowledge): rejected —
  mixed semantics, knowledge attachments hang on BoardMemory JSON,
  references need their own entity binding + inheritance.
- **Files as deliverables:** rejected — deliverables are agent output,
  references are operator input; separate lifecycles.
- **Agent API for retrieval:** unnecessary — the 1:1 mount makes the paths directly
  readable; less attack surface than a download scope.

## Consequences

- References appear automatically in the files browser (root `references`,
  capture-at-write into the file_index + periodic walker).
- Schedule job templates do not (yet) support files — deliberately.
- Host agents outside the mount (none known) would not see the paths.
