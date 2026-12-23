/**
 * The first line of a chat that "New chat" began in the chat core. It goes
 * through the core's own route, like every later line from the new view
 * (`POST /chat-record/chats/{id}/messages`, lib/chatCore/transport.ts).
 *
 * Its message id is kept until the line went through: a repeat of the same
 * words into the same chat (an answer that was lost) carries the same id, so
 * the core stores it once. Other words, or the same words once they arrived,
 * are a new message.
 */
import { httpTransport } from "@/lib/chatCore/transport";

const tried = new Map<string, string>();

export async function sendIntoCoreChat(chatId: string, text: string): Promise<void> {
  const key = `${chatId}\n${text}`;
  const messageId = tried.get(key) ?? crypto.randomUUID();
  tried.set(key, messageId);
  await httpTransport(chatId).send({ messageId, text, attachments: [] });
  tried.delete(key);
}
