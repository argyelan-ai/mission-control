/**
 * The `@` file mention of the conversation composer: keys, aria, the request
 * flow and the texts. What looks like a browser is checked live (DESIGN.md).
 */
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Prose } from "../Prose";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";
import { FakeServer, answer, stamp, turn } from "@/lib/chatCore/__tests__/fakeServer";
import { Refused, type Transport } from "@/lib/chatCore/transport";
import type { ChatFileList } from "@/lib/chatCore/types";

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

const files = (paths: [string, string][], truncated = false): ChatFileList => ({
  root: "/workspace",
  files: paths.map(([path, name]) => ({ path, name })),
  truncated,
});

function deferred<T>() {
  let resolve!: (v: T | PromiseLike<T>) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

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
const search = async (value: string, ms = 150) => {
  write(value);
  await tick(ms);
};
const options = () => screen.getAllByRole("option");
const settle = async (pending: Map<string, ReturnType<typeof deferred<ChatFileList>>>, q: string, list: ChatFileList) => {
  await act(async () => {
    pending.get(q)!.resolve(list);
  });
  await tick();
};

describe("the file list at the field", () => {
  it("moves with the arrow keys and takes the highlighted file with Enter or Tab", async () => {
    transport = server.transport({
      files: async (q) => (q === "lib"
        ? files([["src/lib/util.ts", "util.ts"]])
        : files([["src/app.ts", "app.ts"], ["src/other.ts", "other.ts"]])),
    });
    await show();
    await search("@src");
    expect(options()).toHaveLength(2);
    expect(options()[0]).toHaveAttribute("aria-selected", "true");

    fireEvent.keyDown(field(), { key: "ArrowDown" });
    expect(options()[1]).toHaveAttribute("aria-selected", "true");
    expect(options()[0]).toHaveAttribute("aria-selected", "false");
    fireEvent.keyDown(field(), { key: "ArrowUp" });
    expect(options()[0]).toHaveAttribute("aria-selected", "true");
    fireEvent.keyDown(field(), { key: "ArrowDown" });
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(field()).toHaveValue("@src/other.ts ");

    write("@lib");
    await tick(150);
    fireEvent.keyDown(field(), { key: "Tab" });
    await tick();
    expect(field()).toHaveValue("@src/lib/util.ts ");
  });

  it("never sends while a file is to choose; without a match Enter sends as usual", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({
      send,
      files: async (q) => (q === "src"
        ? files([["src/app.ts", "app.ts"]])
        : files([])),
    });
    await show();
    await search("@src");
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).not.toHaveBeenCalled();
    expect(field()).toHaveValue("@src/app.ts ");

    write("@zzz");
    await tick(150);
    expect(screen.getByText(en.conversation.files.none)).toBeInTheDocument();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).toHaveBeenCalledTimes(1);
    expect(send).toHaveBeenCalledWith(expect.objectContaining({ text: "@zzz" }));
    expect(field()).toHaveValue("");
  });

  it("a file chosen in the middle of a text closes the list for good, and Enter sends", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({ send, files: async () => files([["src/app.ts", "app.ts"]]) });
    await show();
    write("see @co and more", 7);
    await tick(150);
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(field()).toHaveValue("see @src/app.ts and more");
    fireEvent.select(field());
    await tick(150);
    expect(screen.queryByRole("listbox")).toBeNull();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).toHaveBeenCalledWith(expect.objectContaining({ text: "see @src/app.ts and more" }));
  });

  it("opens again at the same place after Escape and sending", async () => {
    transport = server.transport({ files: async () => files([["src/app.ts", "app.ts"]]) });
    await show();
    await search("@src");
    fireEvent.keyDown(field(), { key: "Escape" });
    await search("@src/a");
    expect(screen.queryByRole("listbox"), "the same word stays closed").toBeNull();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(field()).toHaveValue("");
    await search("@");
    expect(options()).toHaveLength(1);
  });

  it("Enter waits for a search on its way, but not for ever", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({ send, files: () => new Promise(() => {}) });
    await show();
    await search("ask @anna");
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).not.toHaveBeenCalled();
    await tick(3000);
    expect(screen.getByText(en.conversation.files.error)).toBeInTheDocument();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).toHaveBeenCalledWith(expect.objectContaining({ text: "ask @anna" }));
  });

  it("Shift+Enter and a held Enter choose nothing", async () => {
    transport = server.transport({ files: async () => files([["src/app.ts", "app.ts"]]) });
    await show();
    await search("@src");
    fireEvent.keyDown(field(), { key: "Enter", shiftKey: true });
    fireEvent.keyDown(field(), { key: "Enter", repeat: true });
    await tick();
    expect(field()).toHaveValue("@src");
  });

  it("closes with Escape only the list and leaves a running turn alone", async () => {
    const cancel = vi.fn(async () => ({ withdrawn: [] }));
    transport = server.transport({
      cancel,
      files: async () => files([["src/app.ts", "app.ts"]]),
    });
    server.write("t", turn("running"), { turn: "T" });
    await show();
    await search("@src");
    expect(screen.getByRole("listbox")).toBeInTheDocument();

    fireEvent.keyDown(field(), { key: "Escape" });
    await tick();
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(field()).toHaveValue("@src");
    expect(cancel).not.toHaveBeenCalled();
    expect(screen.queryByText(en.conversation.composer.escAgain)).toBeNull();
  });

  it("keeps the chosen row in sight", async () => {
    const seen: string[] = [];
    Element.prototype.scrollIntoView = function (this: Element) {
      seen.push(this.textContent ?? "");
    };
    try {
      transport = server.transport({ files: async () => files([["a.ts", "a.ts"], ["b.ts", "b.ts"]]) });
      await show();
      await search("@ts");
      fireEvent.keyDown(field(), { key: "ArrowDown" });
      expect(seen.at(-1)).toBe("b.ts");
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it("chooses on a tap and keeps the focus in the field", async () => {
    transport = server.transport({ files: async () => files([["src/app.ts", "app.ts"]]) });
    await show();
    await search("@src");
    const option = options()[0];
    expect(fireEvent.mouseDown(option), "a press must not take the focus").toBe(false);
    fireEvent.click(option);
    await tick();
    expect(field()).toHaveValue("@src/app.ts ");
    expect(field()).toHaveFocus();
  });

  it("replaces the typed word with @path and a space, puts the caret behind it, and keeps the draft", async () => {
    transport = server.transport({ files: async () => files([["src/app.ts", "app.ts"]]) });
    await show();
    await search("look at @src");
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    const el = field() as HTMLTextAreaElement;
    expect(el.value).toBe("look at @src/app.ts ");
    expect([el.selectionStart, el.selectionEnd]).toEqual([el.value.length, el.value.length]);
    const key = Object.keys(window.localStorage).find((k) => k.startsWith("chat.draft."));
    expect(key).toBeTruthy();
    expect(JSON.parse(window.localStorage.getItem(key!)!).text).toBe("look at @src/app.ts ");
  });

  it("exposes itself as a labelled listbox with the active option named by the field", async () => {
    transport = server.transport({
      files: async () => files([["src/app.ts", "app.ts"], ["src/other.ts", "other.ts"]]),
    });
    await show();
    await search("@src");
    const list = screen.getByRole("listbox", { name: en.conversation.files.label });
    const rows = within(list).getAllByRole("option");
    expect(list).toHaveClass("max-h-[40dvh]", "overflow-y-auto");
    expect(rows[0]).toHaveClass("touch:min-h-11");
    expect(field()).toHaveAttribute("aria-expanded", "true");
    expect(field()).toHaveAttribute("aria-controls", list.id);
    expect(field()).toHaveAttribute("aria-activedescendant", rows[0].id);
    expect(rows[0]).toHaveAttribute("aria-selected", "true");
    expect(rows[1]).toHaveAttribute("aria-selected", "false");
    const spans = [...rows[0].querySelectorAll("span")];
    expect(spans.map((s) => s.textContent)).toEqual(["app.ts", "src"]);
    expect(spans[0]).toHaveClass("truncate");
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
  it("asks nothing while no @ word is typed, and draws no finished turn again", async () => {
    const files = vi.fn(async () => ({ root: "/workspace", files: [], truncated: false }));
    transport = server.transport({ files });
    server.write("t1", turn("ended"), { turn: "A" });
    server.write("a1", answer("first"), { turn: "A" });
    await show();
    drawn.length = 0;

    write("letters");
    await tick(250);

    expect(files).not.toHaveBeenCalled();
    expect(screen.queryByRole("listbox")).toBeNull();
    expect([...drawn]).toEqual([]);
  });

  it("keeps the last answer while the next loads and drops a late answer", async () => {
    const pending = new Map<string, ReturnType<typeof deferred<ChatFileList>>>();
    const files = vi.fn((q: string) => {
      const d = deferred<ChatFileList>();
      pending.set(q, d);
      return d.promise;
    });
    transport = server.transport({ files });
    await show();

    await search("@a", 130);
    await settle(pending, "a", filesFor("alpha"));
    expect(options().map((o) => o.textContent)).toEqual(["alpha.tsxsrc"]);

    write("@ab");
    await tick(50);
    expect(options().map((o) => o.textContent)).toEqual(["alpha.tsxsrc"]);
    await tick(80);
    expect(files).toHaveBeenCalledWith("ab", expect.any(AbortSignal));
    expect(options().map((o) => o.textContent)).toEqual(["alpha.tsxsrc"]);
    await settle(pending, "ab", filesFor("beta"));
    expect(options().map((o) => o.textContent)).toEqual(["beta.tsxsrc"]);

    await search("@abc", 130);
    expect(options().map((o) => o.textContent)).toEqual(["beta.tsxsrc"]);
    await search("@abcd", 130);
    expect(options().map((o) => o.textContent)).toEqual(["beta.tsxsrc"]);
    await settle(pending, "abcd", filesFor("delta"));
    expect(options().map((o) => o.textContent)).toEqual(["delta.tsxsrc"]);
    await settle(pending, "abc", filesFor("gamma"));
    expect(options().map((o) => o.textContent)).toEqual(["delta.tsxsrc"]);
    expect(screen.queryByText("gamma.tsx")).toBeNull();
  });
});

describe("the texts in German", () => {
  it("says searching, no match, no folder, error and that only part was searched", async () => {
    transport = server.transport({
      files: async (q) => {
        if (q === "nf") throw new Refused(404, "no_workspace");
        if (q === "err") throw new Refused(500, "failed");
        if (q === "many") return files([["src/a.ts", "a.ts"]], true);
        return files([]);
      },
    });
    await show("de");

    write("@slow");
    await tick(10);
    expect(screen.getByRole("listbox", { name: "Dateien" })).toBeInTheDocument();
    expect(screen.getByText("Suche …")).toBeInTheDocument();

    write("@leer");
    await tick(150);
    expect(screen.getByText("Keine Datei passt.")).toBeInTheDocument();

    write("@nf");
    await tick(150);
    expect(screen.getByText("Dieser Chat hat keinen Ordner.")).toBeInTheDocument(); // lang-de-ok
    await tick(5_000); // the time limit does not write over the reason
    expect(screen.getByText("Dieser Chat hat keinen Ordner.")).toBeInTheDocument(); // lang-de-ok

    write("@err");
    await tick(150);
    expect(screen.getByText("Die Dateien sind gerade nicht lesbar.")).toBeInTheDocument(); // lang-de-ok

    write("@many");
    await tick(150);
    expect(screen.getByText("Nur ein Teil eines grossen Ordners wurde durchsucht.")).toBeInTheDocument(); // lang-de-ok
    expect(options()[0]).toHaveTextContent("a.ts");
  });
});

function filesFor(name: string): ChatFileList {
  return files([[`src/${name}.tsx`, `${name}.tsx`]]);
}
