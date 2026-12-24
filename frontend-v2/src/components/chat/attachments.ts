/**
 * Detect attachment references in the message text.
 *
 * The composer appends attachments to the message as their own line
 * `[Anhang: /pfad/datei.png]` — the CLI reads the file via exactly this path. In the history lang-de-ok
 * there should be no path line, though, but a tile.
 *
 * Why parse at all instead of transferring the attachments separately:
 * The history is the CLI's TRANSCRIPT, not our database. What is
 * there is the text the agent received — there is nothing more. The
 * tile is therefore recovered from the text; that keeps the send path free
 * of a side channel the CLI does not know anyway.
 */

export interface ParsedAttachmentRef {
  path: string;
  name: string;
  isImage: boolean;
  /** The location in the language of the files endpoint, IF known: the
   *  attachment endpoint delivers it directly. Attachments recovered
   *  from the transcript do not have it — there is only the path the
   *  agent saw. `ChatAttachmentTile` then falls back to that. */
  root?: string;
  subpath?: string;
}

export interface ParsedMessage {
  /** The text without the attachment lines (may be empty — an image alone is
   *  a full-fledged message). */
  text: string;
  attachments: ParsedAttachmentRef[];
}

const IMAGE_EXTENSIONS = new Set([
  "png", "jpg", "jpeg", "gif", "webp", "heic", "heif", "bmp", "avif",
]);

// Deliberately narrow: the line must stand ALONE and look exactly like the
// composer writes it. An agent that happens to write about
// "[Anhang: …]" in its answer must not produce a tile — and neither lang-de-ok
// may a user who types the character sequence in the middle of a sentence.
const ATTACHMENT_LINE = /^\[Anhang:\s*(.+?)\]$/;
// The line the chat core writes since ADR-119: where the file lies in the
// agent's working folder, then its original name in JSON quotes, its type and
// size. The person sees a tile, never the line.
const SHELF_LINE = /^\[Attachment: (\/[^|\n]+?) \| name (".*)\]$/;

function shelfLine(line: string): ParsedAttachmentRef | null {
  const match = SHELF_LINE.exec(line);
  if (!match) return null;
  let name: string;
  try {
    // The name is a JSON string; what follows it are the type, size and note.
    const quoted = match[2];
    let end = 1;
    while (end < quoted.length && quoted[end] !== '"') end += quoted[end] === "\\" ? 2 : 1;
    name = JSON.parse(quoted.slice(0, end + 1));
    if (!quoted.slice(end + 1).startsWith(" | ")) return null;
  } catch {
    return null;
  }
  const ext = name.includes(".") ? name.split(".").pop()!.toLowerCase() : "";
  return { path: match[1], name, isImage: IMAGE_EXTENSIONS.has(ext) };
}

export function splitAttachments(text: string): ParsedMessage {
  const attachments: ParsedAttachmentRef[] = [];
  const kept: string[] = [];

  for (const line of (text ?? "").split("\n")) {
    const shelved = shelfLine(line.trim());
    if (shelved) {
      attachments.push(shelved);
      continue;
    }
    const match = ATTACHMENT_LINE.exec(line.trim());
    if (!match) {
      kept.push(line);
      continue;
    }
    const path = match[1].trim();
    if (!path) {
      kept.push(line);
      continue;
    }
    const name = path.split("/").pop() || path;
    // The checksum prefix (16 hex + hyphen) is storage technology,
    // not part of the name the operator gave the file.
    const display = name.replace(/^[0-9a-f]{16}-/, "");
    const ext = display.includes(".") ? display.split(".").pop()!.toLowerCase() : "";
    attachments.push({ path, name: display, isImage: IMAGE_EXTENSIONS.has(ext) });
  }

  return { text: kept.join("\n").trim(), attachments };
}
