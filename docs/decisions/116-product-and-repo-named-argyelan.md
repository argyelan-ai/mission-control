# ADR-116 — The product and its repository are named Argyelan; technical ids keep the old name

**Status:** Accepted (operator decision 2026-12-22)
**Date:** 2026-12-22
**Scope:** Architecture/Direction · Release/Update · Docs

## Context

"Mission Control" is a generic name and no longer describes the product. The
repository moved from `argyelan-ai/mission-control` to `argyelan-ai/argyelan`
on 2026-12-22. GitHub redirects the old web, git, raw and API addresses.

The timing matters for updates. The self-update engine (ADR-094) checks that a
release was signed by the workflow of one exact repository. That check is on
`main`, but in no published release (latest: v0.3.1). Renaming after the next
release would have made existing installs reject every later one.

## Decision

1. The product name is **Argyelan**, the repository is `argyelan-ai/argyelan`.
   Links, the installer, the release workflow and the signer identity use it.
2. Technical ids stay: the compose project `mission-control`, the database
   `mission_control`, `~/.mc`, the `mc` CLI, `MC_*` variables, `mc-*` images,
   and existing install and checkout folders. Data volumes and running agents
   hang on them, and nobody reads them in the UI.
3. "MC" stays valid as the short name in code and docs.
4. Nobody creates a new `argyelan-ai/mission-control`. That would end the
   redirect older installs rely on.
5. Older ADRs, changelog entries and recorded fixtures keep the old name.

## Consequences

- v0.3.1 does not follow redirects in its update check, so its "new version"
  banner stays silent. `install.sh --update` still works through the redirect.
- A later change of a technical id needs its own ADR with a migration path.
