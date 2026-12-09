/**
 * Extension point `palette.command` (ADR-107): the commands in Cmd-K.
 * Sabotage probe: change the new-chat entry's `run` to another href → red.
 */
import { describe, it, expect, vi } from "vitest";
import { NAV_SETTINGS_HREF, paletteCommands } from "../paletteCommands";
import { sectionHref } from "@/components/settings/sections";
import { ALL_CHATS_HREF, NEW_CHAT_HREF } from "@/lib/chatLinks";

describe("palette.command built-ins", () => {
  it("are New chat, All chats and Customise navigation, in that order", () => {
    expect(paletteCommands.all().map((c) => c.id)).toEqual(["new-chat", "all-chats", "nav-settings"]);
  });

  it("Customise navigation opens Settings › Navigation (the same link as the settings list)", () => {
    expect(NAV_SETTINGS_HREF).toBe(sectionHref("navigation"));
  });

  it.each([
    ["new-chat", NEW_CHAT_HREF],
    ["all-chats", ALL_CHATS_HREF],
    ["nav-settings", NAV_SETTINGS_HREF],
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
