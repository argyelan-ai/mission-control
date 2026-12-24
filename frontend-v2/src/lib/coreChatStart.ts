/**
 * The first line of a chat that "New chat" began in the chat core. It goes
 * through the core's own route, like every later line from the new view
 * (`POST /chat-record/chats/{id}/messages`, lib/chatCore/transport.ts).
 *
 * The draft's composer stored its pictures for today's chats and wrote them
 * into the text as `[Anhang: path]` lines. A chat in the core takes them as lang-de-ok
 * attachments of its own: each picked file is uploaded into the chat, its
 * line leaves the text, and the message carries the attachment's id. A line
 * without its file (none was handed over) stays in the text.
 *
 * Its message id is kept until the caller has heard that the line went
 * through (`forgetCoreSend`): a repeat of the same words into the same chat
 * (an answer that was lost, a send aborted at its limit that the server
 * stored all the same) carries the same id, so the core stores it once.
 * Pictures already uploaded for those words are not uploaded again. Other
 * words, or the same words once forgotten, are a new message.
 */
import { splitAttachments } from "@/components/chat/attachments";
import { httpTransport } from "@/lib/chatCore/transport";
import type { SentAttachment } from "@/lib/chatCore/types";

export interface CoreFile {
  path: string;
  file: File;
}

const tried = new Map<string, string>();
/** Uploads done for a key's words, by path: a repeat sends the same ones. */
const uploaded = new Map<string, Map<string, SentAttachment>>();

const keyOf = (chatId: string, body: string) => `${chatId}\n${body}`;

/** The caller heard the line arrive: the same words again are a new message. */
export function forgetCoreSend(chatId: string, body: string): void {
  tried.delete(keyOf(chatId, body));
  uploaded.delete(keyOf(chatId, body));
}

export async function sendIntoCoreChat(chatId: string, body: string, files: CoreFile[] = [], signal?: AbortSignal): Promise<void> {
  const parsed = splitAttachments(body);
  const byPath = new Map(files.map((f) => [f.path, f.file]));
  const carried = parsed.attachments.flatMap((a) => {
    const file = byPath.get(a.path);
    return file ? [{ path: a.path, file }] : [];
  });
  const left = parsed.attachments.filter((a) => !byPath.has(a.path)).map((a) => `[Anhang: ${a.path}]`); // lang-de-ok
  const text = [parsed.text.trim(), ...left].filter(Boolean).join("\n");
  const key = keyOf(chatId, body);
  const messageId = tried.get(key) ?? crypto.randomUUID();
  tried.set(key, messageId);
  const transport = httpTransport(chatId);
  const abort = signal ?? new AbortController().signal;
  const done = uploaded.get(key) ?? new Map<string, SentAttachment>();
  uploaded.set(key, done);
  const attachments: SentAttachment[] = [];
  for (const c of carried) {
    const had = done.get(c.path);
    const one = had ?? (await transport.upload(c.file, abort));
    done.set(c.path, one);
    attachments.push(one);
  }
  await transport.send({ messageId, text, attachments });
}
