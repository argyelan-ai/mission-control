# ADR-040 — Portable File Access (HTTP streaming primary, native open optional)

**Status:** Accepted
**Date:** 2026-06-18
**Scope:** Backend/Files · Backend/DB · Frontend/Pages · Infra/Reusability

_Translated from German 2026-12; content unchanged._

## Context

MC had no global files view. Files existed only as task-bound *deliverables* in a task's Deliverables tab. Three problems drove the decision:

1. **Mobile bug:** The "Open folder" button called a backend action that ran `open -R <path>` **on the host machine** (`tasks.py:open_deliverable` → host helper `:8765`). Server-side `open` is by definition phone-blind: it acts on the operator's desktop Finder, never on the phone, and silently swallowed errors.
2. **No overview:** The operator wanted to browse the real folder structures + files across all of MC (deliverables, workspaces, vault, screenshots, "everything").
3. **Not reusable:** The file layer was nailed to the operator's machine — macOS-only `open`, `HOME_HOST` with the literal default `/Users/YOUR_USER`, a hard-coded Tailscale IP `100.x.x.x` in product code, duplicated path resolvers, an any-absolute-path read-exposure fallback, and `~/.mc/secrets` right next to browsable folders.

Additional constraint: The fleet is **multi-runtime** (`agent.agent_runtime ∈ {cli-bridge, host, claude-code, manual}`, ADR-029). Only cli-bridge needs a container↔host path rewrite (`dispatch.py`); host workers write deliverables without a slug subfolder. This asymmetry was scattered over three places + the slug was recomputed from `agent.name` on every read (breaks on rename).

## Decision

**File bytes are always streamed portably over HTTP** (`fs_service.read_stream` → `FileResponse`), and that is the primary access (phone-correct). **Native macOS "Open in Finder" is an optional, capability-detected bonus** — available per entry only if a real host path exists AND the helper (`:8765`) is reachable; otherwise silently hidden instead of failing.

Structurally:
- **`fs_roots`** — a registry of the browsable `~/.mc` subtrees (single source of truth) that replaces the scattered `HOME_HOST + "/.mc/..."` string building + the duplicate write/read prefix list. `secrets`, token-carrying `agents/*/claude-config`, `browser-profiles`, `logs`, `backups` are **hard-excluded** (never registered as a root).
- **`fs_service`** — the ONE sandboxed access with **one** containment guard (`safe_join`: realpath must stay inside the root, no `..`/symlink escape/NUL). The runtime-aware `resolve_deliverable` consolidates the two resolver copies (`deliverable_fs_resolver` + `tasks.py` inline) and drops the `.mc-deliverables` hyphen landmine.
- **`file_index`** — a DB accelerator for listing/search (capture-at-write on deliverable registration + periodic background walk). **Accelerator only** — bytes never come from the index, only listings; contents are therefore never stale.
- **stable `agents.slug` column** (before_insert, rename-proof) instead of recomputing from `agent.name`.
- **`/api/v1/files` router** + `api.files` frontend namespace + global `/files` page.
- Portability: `HOME_HOST → settings.home_host` (default `Path.home()`, fail-loud warning), `PUBLIC_HOST`/`EXTRA_CORS_ORIGINS` instead of literal IPs.

## Alternatives

- **Thin (HTTP-only, deliverables-aggregated, native open removed entirely):** Maximally portable, smallest surface. → Rejected because the operator wanted to keep the Finder reveal on his own Mac AND a real FS browser over the ~8 roots (not just deliverables) was required.
- **Physical layout normalization now** (have host workers physically write to `~/.mc/deliverables/<slug>/<task_id>/`): Would permanently remove the on-disk asymmetry. → **Deferred** because it touches the high-risk dispatch path (`dispatch_message_builder`), the `mc deliverable` CLI and the task-scoped path validation (security) + would need a file migration of existing deliverables. The consolidated resolver already handles **both** layouts uniformly + tested — the actual bug is gone; physical relocation is a separate, focused task with a dry run.

## Consequences

### Positive
- Mobile-correct by default: in-browser preview + download work without any macOS dependency (phone, Linux, headless, multi-user).
- Native Finder reveal remains as a graceful macOS bonus (capability-detected, hidden instead of silently failing).
- Reusability leaks removed: one FS SSoT + one containment guard, no literal `/Users/YOUR_USER`, no hard-coded Tailscale IP, `secrets` never browsable.
- Rename-proof deliverable paths (stable slug); one resolver instead of three copies.

### Negative
- A generalized FS browser is a real security surface — the root allowlist + containment guard must stay rigorous (the any-absolute-path fallback was removed from the browse path; it remains in the legacy deliverable resolver, since that serves write-validated DB paths).
- The `file_index` can briefly deviate from disk between two walks (listings only; never bytes). Reconciled by capture-at-write + re-walk.
- CORS/phone links now need `PUBLIC_HOST` in `.env` — the operator's existing access breaks until `PUBLIC_HOST=<tailscale-ip>` is set (deliberate trade for portability).
- The on-disk deliverable asymmetry (slug vs. no slug) physically remains (bridged by the resolver) until the separate migration.

## References

- Affected files: `backend/app/services/fs_roots.py`, `backend/app/services/fs_service.py`, `backend/app/services/file_indexer.py`, `backend/app/models/file_index.py`, `backend/app/models/agent.py` (slug), `backend/app/routers/files.py`, `backend/app/routers/tasks.py` (resolver delegate), `backend/app/config.py` (home_host/public_host), `frontend-v2/src/app/files/page.tsx`, `frontend-v2/src/lib/api.ts` (api.files)
- Supersedes (partially): ADR-022 (mc-home-workspace-layout) — its single-macOS-host assumption for file access (Finder reveal as the only way) is replaced by HTTP-streaming-primary. ADR-022 remains valid for the ~/.mc layout itself.
- Related ADRs: ADR-029/031 (Hermes host-worker + deliverable dual-path), ADR-033 (secrets boundary — secrets never browsable), ADR-034 (vault-as-source-of-truth)
- Spec: `docs/superpowers/specs/2026-06-18-mc-files-system-design.md` · Plan: `docs/superpowers/plans/2026-06-18-mc-files-system.md`
