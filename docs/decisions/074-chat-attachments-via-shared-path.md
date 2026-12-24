# ADR-074 — Chat attachments via a shared path instead of a new protocol

**Status:** Accepted · amended by [ADR-119](119-chat-attachments-in-the-working-folder.md) for chats of the chat core (the file is copied into the agent's working folder)
**Date:** 2026-08-19
**Scope:** Backend/Services · Backend/API · Frontend/Pages · Security

_Translated from German 2026-12; content unchanged._

## Context

The sessions chat view (ADR-073) could only deliver text: the input types into
the running TUI (tmux `send-keys`, or the WS bridge for host agents). The
operator wanted to be able to send images and files — his real workflow is a
screenshot with `Cmd+Shift+4`, then `Cmd+V`, and on the phone a photo from the
gallery or fresh from the camera.

So an attachment has to reach a CLI that only accepts a single line of text.
The obvious option would have been a side channel — a dedicated endpoint that
pushes image data to the agent. But none of the four harnesses has one: we
remote-control interactive CLIs, we do not replace them (ADR-072).

The decisive observation: all harnesses **read files via paths**. So no new
transport is needed, only a path that is the same on both sides.

Two further requirements came from the operator and are binding:

1. **All agents, all file types.** Whether an agent understands a file is not
   the UI's promise. No harness gates, no MIME list.
2. The route must work on **desktop and phone**.

## Decision

An attachment is stored as an **agent reference** under
`~/.mc/references/agent/<agent-id>/<checksum>-<name>`, and its
**absolute path** is appended to the message as its own line
(`[Anhang: /pfad]`, i.e. "[Attachment: /path]"). The CLI reads the file itself.

Storage goes through `services/reference_ingest.py` — the same store that the
References upload and the Slack file ingest use. The ownership kind
`reference_files.agent_id` (migration 0172) describes exactly this case: a
file the operator sends top-level in the chat belongs to the AGENT and not to a
task. The two rules that do not fit a running chat have become parameters there
instead of a reason for a second store: `allowed_mimes=None` (all file types)
and `max_files=None` (no cap of 20). The default stays strict — the References
upload and the Slack ingest behave unchanged.

This folder was chosen because it is mounted into **every** agent container at
*exactly the same absolute path* (`${HOME}/.mc/references:${HOME}/.mc/references:ro`)
and host agents read it directly anyway. One path therefore applies everywhere —
there is no per-agent translation and no copy.

The history recovers the tiles from the text (`attachments.ts`). The CLI's
transcript remains the only source: a side channel would be a source that the
chat could no longer display after a reload.

## Alternatives

- **Dedicated attachment channel to the CLI** (image data directly to the agent)
  → Rejected: none of the four harnesses has such an input. It would have meant
  replacing the CLI instead of remote-controlling it — the boundary ADR-072 draws.
- **Storage under `~/.mc/workspaces/<slug>/uploads/`** (the first draft) →
  Rejected: the workspace mount is called `/workspace` in the container, but
  something else on the host. That would have needed a per-agent path
  translation — and would not have worked at all for host agents,
  which have no such mount.
- **Storage under the registered `attachments` root** → Rejected: the root is
  registered in `fs_roots`, but does not exist on disk and is not mounted
  anywhere. Usable only after a compose change and a rebuild of all
  containers — effort with no payoff, since `references` is already everywhere.
- **A second store next to `reference_ingest`** (`services/chat_attachments.py`,
  the first draft of this ADR) → Rejected and rolled back: it was justified by
  the 20-file limit and the MIME allowlist — both obstacles that had to become
  parameters and were no justification for a parallel storage path. The price
  was real: attachments stayed behind orphaned when their agent was deleted
  (`delete_references_for(agent_id=…)` only cleans up references), there was no
  DB row, and the traversal guard, the checksum prefix and the realpath
  counter-check existed twice. Conversely, the rollback gave the shared store
  something it did not have yet: **atomic writing** (`.part` → `os.replace`) —
  before, an abort in the middle of writing could leave a half file under the
  target name, which the agent reads without any error message. This now
  applies to all three routes.

## Consequences

### Positive

- No new protocol, no side channel, no change to the CLIs.
- One path for all harnesses **and** for host agents.
- The history stays fully reconstructible from the transcript.
- Proven live before the build: a test image was stored, the agent reproduced
  the image content correctly.

### Negative

- **Allowing all file types brought a security change with it.** Until now the
  Files browser served every file inline with an extension-based MIME; the only
  protection was the MIME allowlist of the References uploads (review finding
  M1, stored XSS in the app origin). With free uploads this assumption no longer
  holds. `fs_service.read_stream` therefore now **always** serves active content
  (HTML/SVG/XML/JS) as a download with a neutral content type — for **all**
  Files roots, not only for the chat. This is a repo-wide behaviour change:
  anyone who used to expect an SVG preview in the file browser now gets a
  download.
- The folder grows. There is **no age window**: attachments disappear with
  their agent (`delete_references_for(agent_id=…)` when the agent is deleted),
  like any other reference. An additional 30-day run over the same tree would
  have been a second cleanup rule for the same files — and it would have
  removed attachments under still-existing messages whose path remains in the
  transcript. Knowingly accepted: whoever never deletes an agent accumulates
  attachments; this is visible in the Files browser and can be deleted by hand.
- The detection "is this an image?" exists twice (backend for the response,
  frontend for the recovery from the transcript text). Both lists have to be
  maintained together.
- Whether an agent can really read the attachment is deliberately not promised
  by the UI.

## References

- Affected files: `backend/app/services/reference_ingest.py`
  (`allowed_mimes` / `max_files` / atomic writing / `is_image_reference`),
  `backend/app/routers/agent_chat.py` (`POST /agents/{id}/chat/attachment`),
  `backend/app/services/fs_service.py` (`read_stream`, active content),
  `frontend-v2/src/components/chat/Composer.tsx`,
  `frontend-v2/src/components/chat/attachments.ts`,
  `frontend-v2/src/components/chat/ChatAttachmentTile.tsx`,
  `frontend-v2/src/hooks/useAuthBlob.ts`
- Related ADRs: ADR-072 (adapter contract), ADR-073 (transcript tailing),
  ADR-053 (reference files), ADR-022 (`~/.mc` layout)
