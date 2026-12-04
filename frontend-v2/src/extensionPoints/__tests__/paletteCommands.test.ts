/**
 * Extension point `palette.command` (ADR-107): the commands in Cmd-K.
 * Sabotage probe: change the new-chat entry's `run` to another href → red.
 */
import { describe, it, expect, vi } from "vitest";
import { paletteCommands } from "../paletteCommands";
import { ALL_CHATS_HREF, NEW_CHAT_HREF } from "@/lib/chatLinks";

describe("palette.command built-ins", () => {
  it("are New chat and All chats, in that order", () => {
    expect(paletteCommands.all().map((c) => c.id)).toEqual(["new-chat", "all-chats"]);
  });

  it.each([
    ["new-chat", NEW_CHAT_HREF],
    ["all-chats", ALL_CHATS_HREF],
  ])("%s navigates to %s", (id, href) => {
    const ctx = { navigate: vi.fn(), close: vi.fn() };
    paletteCommands.get(id)!.run(ctx);
    expect(ctx.navigate).toHaveBeenCalledWith(href);
  });

  it("keeps today's search words", () => {
    expect(paletteCommands.get("new-chat")!.keywords).toEqual(["new chat", "neuer chat"]);
    expect(paletteCommands.get("all-chats")!.keywords).toEqual(
      ["all chats", "alle chats", "archive", "archiv", "groups", "gruppen", "heads"],
    );
  });
});
