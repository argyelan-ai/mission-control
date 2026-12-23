/**
 * The first line of a chat that "New chat" began in the chat core. It goes
 * through the core's own route, like every later line from the new view
 * (`POST /chat-record/chats/{id}/messages`, lib/chatCore/transport.ts), with
 * a message id of its own so a repeat is never a second message.
 */
import { httpTransport } from "@/lib/chatCore/transport";

export async function sendIntoCoreChat(chatId: string, text: string): Promise<void> {
  await httpTransport(chatId).send({ messageId: crypto.randomUUID(), text, attachments: [] });
}
