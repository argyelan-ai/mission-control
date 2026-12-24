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
 * Its message id is kept until the line went through: a repeat of the same
 * words into the same chat (an answer that was lost) carries the same id, so
 * the core stores it once. Other words, or the same words once they arrived,
 * are a new message.
 */
import { splitAttachments } from "@/components/chat/attachments";
import { httpTransport } from "@/lib/chatCore/transport";

export interface CoreFile {
  path: string;
  file: File;
}

const tried = new Map<string, string>();

export async function sendIntoCoreChat(chatId: string, body: string, files: CoreFile[] = [], signal?: AbortSignal): Promise<void> {
  const parsed = splitAttachments(body);
  const byPath = new Map(files.map((f) => [f.path, f.file]));
  const carried = parsed.attachments.flatMap((a) => {
    const file = byPath.get(a.path);
    return file ? [{ path: a.path, file }] : [];
  });
  const left = parsed.attachments.filter((a) => !byPath.has(a.path)).map((a) => `[Anhang: ${a.path}]`); // lang-de-ok
  const text = [parsed.text.trim(), ...left].filter(Boolean).join("\n");
  const key = `${chatId}\n${body}`;
  const messageId = tried.get(key) ?? crypto.randomUUID();
  tried.set(key, messageId);
  const transport = httpTransport(chatId);
  const abort = signal ?? new AbortController().signal;
  const attachments = [];
  for (const c of carried) attachments.push(await transport.upload(c.file, abort));
  await transport.send({ messageId, text, attachments });
  tried.delete(key);
}
