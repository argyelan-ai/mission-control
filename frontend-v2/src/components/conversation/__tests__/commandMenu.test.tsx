/**
 * The `/` command menu of the conversation composer: keys, aria, one request
 * per chat and the texts. What looks like a browser is checked live (DESIGN.md).
 */
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Prose } from "../Prose";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";
import { FakeServer, answer, stamp, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";
import type { ChatCommand, ChatCommandList, ChatFileList } from "@/lib/chatCore/types";

// The real provider and catalogs (the global test mock only knows English).
vi.unmock("next-intl");
const { NextIntlClientProvider } = await vi.importActual<typeof import("next-intl")>("next-intl");

const drawn = vi.hoisted(() => [] as string[]);
vi.mock("../Prose", async (real) => {
  const { Prose } = await real<typeof import("../Prose")>();
  return { Prose: (p: Parameters<typeof Prose>[0]) => (drawn.push(p.text), <Prose {...p} />) };
});

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));
const { ConversationView } = await import("../ConversationView");

const list = (commands: ChatCommand[]): ChatCommandList => ({ commands });
const files = (paths: [string, string][]): ChatFileList => ({
  root: "/workspace",
  files: paths.map(([path, name]) => ({ path, name })),
  truncated: false,
});

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    disconnect() {}
  });
  window.localStorage.clear();
  drawn.length = 0;
  server = new FakeServer();
  server.tellsState = true;
  transport = server.transport();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const field = () => screen.getByRole("textbox");
const show = async (locale: "en" | "de" = "en") => {
  render(<NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en} timeZone="UTC"><ConversationView chatId="c" /></NextIntlClientProvider>);
  await tick();
};
const write = (value: string, caret = value.length) => {
  const el = field() as HTMLTextAreaElement;
  el.focus();
  fireEvent.change(el, { target: { value } });
  el.setSelectionRange(caret, caret);
  fireEvent.select(el);
};
const options = () => screen.getAllByRole("option");
const texts = () => options().map((o) => o.textContent);

const COMMANDS: ChatCommand[] = [
  { name: "help", description: "Show available commands" },
  { name: "model", description: "Set the model" },
  { name: "compact", description: "Free up context" },
  { name: "plan", description: "Look at the plan" },
  { name: "plan-review", description: "Review the plan" },
  { name: "share", description: "Share the plan" },
];

describe("the command list at the field", () => {
  it("opens only for a / word at the very start", async () => {
    const commands = vi.fn(async () => list([...COMMANDS, { name: "a-b_c:d", description: null }]));
    transport = server.transport({ commands });
    await show();

    write("letters");
    await tick();
    expect(screen.queryByRole("listbox")).toBeNull();

    for (const [value, caret] of [["/usr/bin", 8], ["/usr/bin", 4], ["see /help", 9], ["/help ", 6], ["/he l", 5], ["a /b", 4]] as [string, number][]) {
      write(value, caret);
      await tick();
      expect(screen.queryByRole("listbox"), value).toBeNull();
    }
    expect(commands).not.toHaveBeenCalled();

    write("/a-b_c:d");
    await tick();
    expect(options().map((o) => o.textContent)).toEqual(["/a-b_c:d"]);
  });

  it("never opens together with the @ file list", async () => {
    const commands = vi.fn(async () => list(COMMANDS));
    const findFiles = vi.fn(async () => files([["src/app.ts", "app.ts"]]));
    transport = server.transport({ commands, files: findFiles });
    await show();

    write("/src");
    await tick();
    expect(screen.getAllByRole("listbox")).toHaveLength(1);
    expect(screen.getByRole("listbox", { name: en.conversation.commands.label })).toBeInTheDocument();
    expect(findFiles).not.toHaveBeenCalled();

    write("@src");
    await tick();
    expect(screen.getAllByRole("listbox")).toHaveLength(1);
    expect(screen.getByRole("listbox", { name: en.conversation.files.label })).toBeInTheDocument();
    expect(commands).toHaveBeenCalledTimes(1);
  });

  it("moves with the arrow keys and takes the highlighted command with Enter or Tab", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({ send, commands: async () => list(COMMANDS) });
    await show();
    write("/pl");
    await tick();
    expect(texts()).toEqual(["/planLook at the plan", "/plan-reviewReview the plan", "/shareShare the plan"]);
    expect(options()[0]).toHaveAttribute("aria-selected", "true");

    fireEvent.keyDown(field(), { key: "ArrowDown" });
    expect(options()[1]).toHaveAttribute("aria-selected", "true");
    expect(options()[0]).toHaveAttribute("aria-selected", "false");
    fireEvent.keyDown(field(), { key: "ArrowUp" });
    expect(options()[0]).toHaveAttribute("aria-selected", "true");
    fireEvent.keyDown(field(), { key: "ArrowDown" });
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(field()).toHaveValue("/plan-review ");
    expect(send).not.toHaveBeenCalled();

    write("/pla");
    await tick();
    fireEvent.keyDown(field(), { key: "Tab" });
    await tick();
    expect(field()).toHaveValue("/plan ");
    expect(send).not.toHaveBeenCalled();
  });

  it("never sends while a command is to choose; without a match Enter sends as usual", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({ send, commands: async () => list(COMMANDS) });
    await show();
    write("/pl");
    await tick();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).not.toHaveBeenCalled();
    expect(field()).toHaveValue("/plan ");

    write("/zzz");
    await tick();
    expect(screen.getByText(en.conversation.commands.none)).toBeInTheDocument();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).toHaveBeenCalledTimes(1);
    expect(send).toHaveBeenCalledWith(expect.objectContaining({ text: "/zzz" }));
    expect(field()).toHaveValue("");
  });

  it.each([
    ["a complete name", "/plan"],
    ["a word only a description holds", "/window"],
    ["the chat's own word, held by another name", "/clear"],
  ])("Enter sends %s as it is typed, and never another command", async (_, typed) => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({
      send,
      commands: async () => list([{ name: "plan-review", description: null }, { name: "plan", description: null }, { name: "clear-cache", description: null }, { name: "compact", description: "Free the window" }]),
    });
    await show();
    write(typed);
    await tick();
    expect(options()[0]).toHaveAttribute("aria-selected", "true");
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).toHaveBeenCalledWith(expect.objectContaining({ text: typed }));
  });

  it("a command chosen in front of more text closes the list for good, and Enter sends", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({ send, commands: async () => list(COMMANDS) });
    await show();
    write("/pl more", 3);
    await tick();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    const el = field() as HTMLTextAreaElement;
    expect(el.value).toBe("/plan more");
    expect([el.selectionStart, el.selectionEnd]).toEqual([5, 5]);
    fireEvent.select(el);
    await tick();
    expect(screen.queryByRole("listbox"), "the chosen word stays closed").toBeNull();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).toHaveBeenCalledWith(expect.objectContaining({ text: "/plan more" }));
  });

  it("opens again at the same place after Escape and sending", async () => {
    const commands = vi.fn(async () => list(COMMANDS));
    transport = server.transport({ commands });
    await show();
    write("/pl");
    await tick();
    fireEvent.keyDown(field(), { key: "Escape" });
    expect(screen.queryByRole("listbox")).toBeNull();
    write("/pla");
    await tick();
    expect(screen.queryByRole("listbox"), "the word stays closed").toBeNull();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(field()).toHaveValue("");
    write("/");
    await tick();
    expect(texts()).toEqual(COMMANDS.map((c) => `/${c.name}${c.description ?? ""}`));
    expect(commands).toHaveBeenCalledTimes(1);
  });

  it("Enter waits for an answer on its way, but not for ever", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({ send, commands: () => new Promise(() => {}) });
    await show();
    write("/pl");
    await tick();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).not.toHaveBeenCalled();
    await tick(3000);
    expect(screen.getByText(en.conversation.commands.error)).toBeInTheDocument();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).toHaveBeenCalledWith(expect.objectContaining({ text: "/pl" }));
  });

  it("Shift+Enter and a held Enter choose nothing", async () => {
    transport = server.transport({ commands: async () => list(COMMANDS) });
    await show();
    write("/pl");
    await tick();
    fireEvent.keyDown(field(), { key: "Enter", shiftKey: true });
    fireEvent.keyDown(field(), { key: "Enter", repeat: true });
    await tick();
    expect(field()).toHaveValue("/pl");
  });

  it("closes with Escape only the list and leaves a running turn alone", async () => {
    const cancel = vi.fn(async () => ({ withdrawn: [] }));
    transport = server.transport({ cancel, commands: async () => list(COMMANDS) });
    server.write("t", turn("running"), { turn: "T" });
    await show();
    write("/pl");
    await tick();
    expect(screen.getByRole("listbox")).toBeInTheDocument();

    fireEvent.keyDown(field(), { key: "Escape" });
    await tick();
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(field()).toHaveValue("/pl");
    expect(cancel).not.toHaveBeenCalled();
    expect(screen.queryByText(en.conversation.composer.escAgain)).toBeNull();
  });

  it("keeps the chosen row in sight", async () => {
    const seen: string[] = [];
    Element.prototype.scrollIntoView = function (this: Element) {
      seen.push(this.textContent ?? "");
    };
    try {
      transport = server.transport({ commands: async () => list(COMMANDS) });
      await show();
      write("/pl");
      await tick();
      fireEvent.keyDown(field(), { key: "ArrowDown" });
      expect(seen.at(-1)).toBe("/plan-reviewReview the plan");
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it("chooses on a tap and keeps the focus in the field", async () => {
    transport = server.transport({ commands: async () => list(COMMANDS) });
    await show();
    write("/pl");
    await tick();
    const option = options()[0];
    expect(fireEvent.mouseDown(option), "a press must not take the focus").toBe(false);
    fireEvent.click(option);
    await tick();
    expect(field()).toHaveValue("/plan ");
    expect(field()).toHaveFocus();
  });

  it("replaces the typed word with /name and a space, puts the caret behind it, and keeps the draft", async () => {
    transport = server.transport({ commands: async () => list(COMMANDS) });
    await show();
    write("/pl");
    await tick();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    const el = field() as HTMLTextAreaElement;
    expect(el.value).toBe("/plan ");
    expect([el.selectionStart, el.selectionEnd]).toEqual([el.value.length, el.value.length]);
    const key = Object.keys(window.localStorage).find((k) => k.startsWith("chat.draft."));
    expect(key).toBeTruthy();
    expect(JSON.parse(window.localStorage.getItem(key!)!).text).toBe("/plan ");
  });

  it("exposes itself as a labelled listbox with the active option named by the field", async () => {
    transport = server.transport({ commands: async () => list(COMMANDS) });
    await show();
    write("/pl");
    await tick();
    const shown = screen.getByRole("listbox", { name: en.conversation.commands.label });
    const rows = within(shown).getAllByRole("option");
    expect(shown).toHaveClass("max-h-[40dvh]", "overflow-y-auto");
    expect(rows[0]).toHaveClass("touch:min-h-11");
    expect(field()).toHaveAttribute("aria-expanded", "true");
    expect(field()).toHaveAttribute("aria-controls", shown.id);
    expect(field()).toHaveAttribute("aria-activedescendant", rows[0].id);
    expect(rows[0]).toHaveAttribute("aria-selected", "true");
    expect(rows[1]).toHaveAttribute("aria-selected", "false");
    const spans = [...rows[0].querySelectorAll("span")];
    expect(spans.map((s) => s.textContent)).toEqual(["/plan", "Look at the plan"]);
    expect(spans[0]).toHaveClass("truncate", "font-mono");
    expect(spans[1]).toHaveClass("truncate", "text-ui-muted-foreground");

    fireEvent.keyDown(field(), { key: "ArrowDown" });
    expect(field()).toHaveAttribute("aria-activedescendant", rows[1].id);
    expect(rows[1]).toHaveAttribute("aria-selected", "true");

    fireEvent.keyDown(field(), { key: "Escape" });
    await tick();
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(field()).not.toHaveAttribute("aria-expanded");
    expect(field()).not.toHaveAttribute("aria-controls");
    expect(field()).not.toHaveAttribute("aria-activedescendant");
  });
});

describe("what the request does", () => {
  it("asks nothing while no / word is typed, and asks once for the chat", async () => {
    const commands = vi.fn(async (_signal: AbortSignal) => list(COMMANDS));
    transport = server.transport({ commands });
    await show();

    write("letters");
    await tick(250);
    expect(commands).not.toHaveBeenCalled();
    expect(screen.queryByRole("listbox")).toBeNull();

    write("/");
    await tick();
    expect(commands).toHaveBeenCalledTimes(1);
    expect(commands.mock.calls[0][0]).toBeInstanceOf(AbortSignal);
    write("/pl");
    await tick(250);
    fireEvent.keyDown(field(), { key: "Escape" });
    write("");
    write("/p");
    await tick();

    expect(commands).toHaveBeenCalledTimes(1);
    expect(texts()).toEqual([
      "/planLook at the plan",
      "/plan-reviewReview the plan",
      "/helpShow available commands",
      "/compactFree up context",
      "/shareShare the plan",
    ]);
  });

  it("searches on the device: name prefix first, then the name, then the description", async () => {
    transport = server.transport({ commands: async () => list(COMMANDS) });
    await show();

    write("/p");
    await tick();
    expect(texts()).toEqual([
      "/planLook at the plan",
      "/plan-reviewReview the plan",
      "/helpShow available commands",
      "/compactFree up context",
      "/shareShare the plan",
    ]);

    write("/MODEL");
    await tick();
    expect(texts()).toEqual(["/modelSet the model"]);

    write("/context");
    await tick();
    expect(texts()).toEqual(["/compactFree up context"]);

    write("/plan");
    await tick();
    expect(texts()).toEqual(["/planLook at the plan", "/plan-reviewReview the plan", "/shareShare the plan"]);
  });

  it("says so when the program reports no commands at all", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({ send, commands: async () => list([]) });
    await show();

    write("/");
    await tick();
    expect(screen.getByText(en.conversation.commands.empty)).toBeInTheDocument();
    expect(screen.queryAllByRole("option")).toHaveLength(0);

    write("/zzz");
    await tick();
    expect(screen.getByText(en.conversation.commands.empty)).toBeInTheDocument();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).toHaveBeenCalledWith(expect.objectContaining({ text: "/zzz" }));
  });

  it("asks again after an empty list: the program may report later", async () => {
    const commands = vi.fn(async () => list(commands.mock.calls.length > 1 ? COMMANDS : []));
    transport = server.transport({ commands });
    await show();
    write("/");
    await tick();
    expect(screen.getByText(en.conversation.commands.empty)).toBeInTheDocument();
    write("");
    await tick();
    write("/");
    await tick();
    expect(options()).toHaveLength(COMMANDS.length);
    write("");
    await tick();
    write("/");
    await tick();
    expect(commands).toHaveBeenCalledTimes(2);
  });

  it("closes when the field loses the focus", async () => {
    transport = server.transport({ commands: async () => list(COMMANDS) });
    await show();
    write("/");
    await tick();
    expect(screen.getByRole("listbox")).toBeInTheDocument();
    fireEvent.blur(field());
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("draws no finished turn again", async () => {
    transport = server.transport({ commands: async () => list(COMMANDS) });
    server.write("t1", turn("ended"), { turn: "A" });
    server.write("a1", answer("first"), { turn: "A" });
    await show();
    drawn.length = 0;

    write("/pl");
    await tick();

    expect([...drawn]).toEqual([]);
  });
});

describe("the texts in German", () => {
  it("says searching", async () => {
    transport = server.transport({ commands: () => new Promise(() => {}) });
    await show("de");
    write("/pl");
    await tick(10);
    expect(screen.getByRole("listbox", { name: "Befehle" })).toBeInTheDocument();
    expect(screen.getByText("Suche …")).toBeInTheDocument();
  });

  it("says no match", async () => {
    transport = server.transport({ commands: async () => list(COMMANDS) });
    await show("de");
    write("/zzz");
    await tick();
    expect(screen.getByText("Kein Befehl passt.")).toBeInTheDocument();
  });

  it("says that the program reports none", async () => {
    transport = server.transport({ commands: async () => list([]) });
    await show("de");
    write("/");
    await tick();
    expect(screen.getByText("Dieses Programm meldet keine Befehle.")).toBeInTheDocument(); // lang-de-ok
  });

  it("says that the commands cannot be read", async () => {
    transport = server.transport({ commands: async () => { throw new Error("down"); } });
    await show("de");
    write("/");
    await tick();
    expect(screen.getByText("Die Befehle sind gerade nicht lesbar.")).toBeInTheDocument(); // lang-de-ok
  });
});
