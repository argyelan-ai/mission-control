# ADR-119 — A chat's files lie in the agent's working folder

**Status:** Accepted (2026-12-24, operator direction: one way for every file type, no special case for pictures) · amends ADR-074 for chats of the chat core (ADR-117)
**Date:** 2026-12-24
**Scope:** Backend/Services · Harness bridges · Frontend/Chat · Docs

## Context

ADR-074 hands a file to an agent as one line, `[Anhang: <absolute path>]`,
with the path of the reference store (`~/.mc/references/…`). The store is
mounted read-only at the same absolute path into every agent container, so
the path is the same everywhere.

In a chat of the chat core this is not enough:

- The line gives a path of the Mac and nothing else: no name, no type, no
  size, no word that the file is there. In a chat of the operator's first
  test the agent doubted the path and searched the whole disk first; its next
  step came 62 s later.
- Measured with the real omp in a throwaway container (one `.3mf` file, six
  runs each way, alternating): with the old line the agent looked around
  first (a pattern search or a listing of its folder) in 4 of 6 runs; with
  the line of this decision in none. The median time from the message to the
  first tool call on the file fell from about 6 s to about 3 s, to the first
  look inside it from about 13 s to about 9.5 s, and the whole turn from about
  25 s to about 17 s.
- A sealed place (ADR-114) has no folder of the Mac at all.
- The store is mounted into every container, so every agent can read every
  agent's files.

## Decision

1. **One way for every file type.** Before a message with files leaves,
   each file is copied to `attachments/<file id>/<name>` inside the working
   folder of the agent's place. The message gets one line per file:

   ```
   [Attachment: /workspace/attachments/<file id>/<name> | name "<original name>" | <type> | <size> | the file lies at this path and is readable]
   ```

   The path is the one the agent sees. The original name is a JSON string,
   so the line stays one line whatever the name holds; the name on disk keeps
   what is harmless (letters of any script, spaces) and puts `_` for what
   ends a line, leaves a folder or reads as the line's own marks.
2. **One function knows the place.** `chat_attachment_shelf.shelf_of(agent)`
   says where MC writes and how the agent sees that folder: a container's
   working folder is `~/.mc/workspaces/<slug>`, mounted at `/workspace`
   (the chat session's cwd); on the Mac itself the same folder by the same
   path. When each chat gets a place of its own, only this function changes.
   A place without a folder MC can write (a sealed place today) refuses files
   with `unsupported`: the person sees it, nothing is sent.
3. **Never a silent send.** A file that is gone or cannot be read when the
   message is sent, or again, is refused with `attachment_unknown` before
   anything is stored or sent.
4. **A copy, never a link.** What the agent changes in its copy is its own;
   the store keeps the original. The same message again gives the same
   bytes and keeps a copy that is there; a copy the agent removed is put
   back. The working folder is the agent's, so MC follows no link in it:
   every folder is opened without following links, step by step from the
   one before.
5. **The copies go with their files.** When the last row of a file goes
   (a chat purged, ADR-117), its copy goes after the commit. A message the
   agent refuses takes its copies back too, unless another message names
   the file.
6. **What the person sees is unchanged.** The view shows MC's words and the
   files beside them, never the line. The core recognises the new line and
   the old one wherever it compares what the agent heard with what MC sent.
   Old messages with `[Anhang: …]` keep their look.

## Consequences

- A file is on disk twice for as long as its chat keeps it (at most
  25 MB per file).
- An agent reads only its own place's copies through the new path. The
  reference store stays mounted as before; taking it out of the containers
  is a separate step.
- Sending a picture itself inside the message (ACP image content) can come
  on top later as a speed-up for models that see; without it everything works
  the same.

## Alternatives

- **Keep the store's path and only add name, type and size** → rejected:
  the path stays one of the Mac, a sealed or per-chat place cannot have it,
  and every agent keeps reading every agent's files there.
- **A link instead of a copy** → rejected: a symbolic link points to a path
  of the Mac that a container does not have the same way, and omp's file
  tools refuse what resolves outside their folders; a hard link would let the
  agent change the store.
- **Pictures as image content, other files as a path** → rejected by the
  operator: the file type must not matter.
