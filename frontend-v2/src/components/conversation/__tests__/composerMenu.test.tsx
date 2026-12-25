/**
 * The row under the message field on the phone: one [+] with a small menu, one
 * button for model and effort, and the back arrow's waiting dot. How it looks
 * is checked live (DESIGN.md).
 */
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import { FakeServer, said, stamp, state } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";

const nav = vi.hoisted(() => ({ waiting: 0 }));
vi.mock("@/components/layout/useNavBadges", () => ({ useNavBadges: () => ({ waiting: nav.waiting, olderWaiting: 0, inbox: 0 }) }));
vi.mock("@/hooks/useNavLayout", () => ({ useNavLayout: () => ({ layout: { main: [{ menu: { badge: "waiting" } }], more: [], off: [] } }) }));
let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));
const { ConversationView } = await import("../ConversationView");

const C = en.conversation.composer;
const MODES = [{ value: "default", name: "Default" }, { value: "plan", name: "Plan" }];
const LEVELS = [{ id: "thinking", category: "thought_level", value: "medium", choices: ["low", "medium", "high"].map((value) => ({ value, name: value })) }];
const doc = (rev: number, more: object = {}) =>
  state(rev, { working: "no", harness: "omp", model: { confirmed: "mc-openai/gpt-x" }, effort: { confirmed: "medium" }, options: LEVELS, settingsFrom: "chat", mode: { value: "default", options: MODES }, ...more } as object);
const setPhone = (phone: boolean) => vi.stubGlobal("matchMedia", (query: string) => ({ matches: phone && query.includes("max-width"), addEventListener() {}, removeEventListener() {} }));

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  setPhone(true);
  nav.waiting = 0;
  window.localStorage.clear();
  server = new FakeServer();
  server.write("m", said("go", "x"));
  server.state = doc(1);
  transport = server.transport({ commands: async () => ({ commands: [{ name: "help", description: "Show available commands" }] }) });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const show = async () => {
  render(<NextIntlClientProvider locale="en" messages={en}><ConversationView chatId="c" onBack={() => {}} /></NextIntlClientProvider>);
  await tick();
};
const row = () => within(document.querySelector<HTMLElement>("[data-composer]")!);
const field = () => screen.getByRole("textbox") as HTMLTextAreaElement;
const names = () => row().getAllByRole("button").map((b) => b.getAttribute("aria-label") ?? b.textContent);
const openMenu = async () => {
  fireEvent.click(row().getByRole("button", { name: C.more }));
  await tick();
  return within(screen.getByRole("dialog", { name: C.more }));
};
const MODEL = "Model gpt-x, Effort Medium, change";

describe("the row", () => {
  it("on the phone holds the menu, the model with its effort, and send", async () => {
    await show();
    expect(names().filter((n) => !/dictat/i.test(n ?? ""))).toEqual([C.more, MODEL, C.send]);
    expect(row().queryByRole("button", { name: C.attach })).toBeNull();
    expect(row().queryByRole("button", { name: en.chat.mode.plan })).toBeNull();
    expect(row().queryByRole("button", { name: "Effort Medium, change" })).toBeNull();
  });

  it("on the desktop stays as it was", async () => {
    setPhone(false);
    await show();
    for (const name of [C.attach, en.chat.mode.plan, "Effort Medium, change"]) expect(row().getByRole("button", { name })).toBeInTheDocument();
    expect(row().queryByRole("button", { name: C.more })).toBeNull();
    expect(row().queryByRole("button", { name: MODEL })).toBeNull();
  });
});

describe("the menu", () => {
  it("opens the file picker within the tap, and closes", async () => {
    await show();
    const click = vi.spyOn(HTMLInputElement.prototype, "click").mockImplementation(() => {});
    const menu = await openMenu();
    fireEvent.click(menu.getByRole("button", { name: C.attachFile }));
    expect(click).toHaveBeenCalledTimes(1);
    await tick(400);
    expect(screen.queryByRole("dialog")).toBeNull();
    click.mockRestore();
  });

  it("a tap into the message field closes it and leaves the caret there", async () => {
    await show();
    await openMenu();
    fireEvent.pointerDown(field());
    fireEvent.mouseDown(field());
    field().focus();
    fireEvent.click(field());
    await tick(400);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(field()).toHaveFocus();
  });

  it("offers no file where the chat takes none", async () => {
    server.state = doc(1, { capabilities: { attachments: [] } });
    await show();
    const menu = await openMenu();
    expect(menu.queryByRole("button", { name: C.attachFile })).toBeNull();
    expect(menu.getByRole("button", { name: en.conversation.commands.label })).toBeInTheDocument();
  });

  it.each([
    ["an empty field", "", "/", "/help "],
    ["words", "look at this", "/ look at this", "/help look at this"],
    ["words after a blank", " look", "/ look", "/help look"],
    ["a command that is begun", "/he now", "/he now", "/help now"],
    ["a path", "/usr/bin", "/ /usr/bin", "/help /usr/bin"],
  ])("opens the commands over %s and loses nothing", async (_n, before, open, after) => {
    await show();
    if (before) fireEvent.change(field(), { target: { value: before } });
    const menu = await openMenu();
    fireEvent.click(menu.getByRole("button", { name: en.conversation.commands.label }));
    expect(field()).toHaveFocus(); // in the tap itself: else iOS shows no keyboard
    await tick(400);
    expect(field()).toHaveFocus();
    expect(field()).toHaveValue(open);
    expect(field().selectionStart).toBe(1);
    fireEvent.click(screen.getByRole("option", { name: /help/ }));
    await tick();
    expect(field()).toHaveValue(after);
  });

  it("opens the commands again after the list was closed with Esc", async () => {
    await show();
    fireEvent.change(field(), { target: { value: "/" } });
    fireEvent.keyDown(field(), { key: "Escape" });
    await tick();
    expect(screen.queryByRole("option")).toBeNull();
    const menu = await openMenu();
    fireEvent.click(menu.getByRole("button", { name: en.conversation.commands.label }));
    await tick(400);
    fireEvent.keyUp(field(), { key: "Shift" }); // a browser reports the new caret by itself
    await tick();
    expect(screen.getByRole("option", { name: /help/ })).toBeInTheDocument();
  });

  it("switches plan mode on and stays open; while it asks, nothing can be tapped twice", async () => {
    let done = () => {};
    const setMode = vi.fn((_: string) => new Promise<void>((r) => { done = r; }));
    transport = server.transport({ setMode });
    await show();
    const menu = await openMenu();
    fireEvent.click(menu.getByRole("switch", { name: C.planFirst }));
    await tick();
    expect(setMode.mock.calls).toEqual([["plan"]]);
    expect(menu.getByRole("switch")).toBeDisabled();
    done();
    await tick();
    expect(screen.getByRole("dialog", { name: C.more })).toBeInTheDocument();
  });

  it("has no plan row where the chat offers no plan mode", async () => {
    server.state = doc(1, { mode: null });
    await show();
    expect((await openMenu()).queryByRole("switch")).toBeNull();
  });
});

describe("plan mode that is on", () => {
  it("stands in the row and one tap ends it", async () => {
    const setMode = vi.fn(async (_: string) => {});
    transport = server.transport({ setMode });
    server.state = doc(1, { mode: { value: "plan", options: MODES } });
    await show();
    fireEvent.click(row().getByRole("button", { name: C.planEnd }));
    await tick();
    expect(setMode.mock.calls).toEqual([["default"]]);
  });

  it("is not shown while it is off", async () => {
    await show();
    expect(row().queryByRole("button", { name: C.planEnd })).toBeNull();
  });
});

describe("the model button", () => {
  it("opens one panel with the model and its effort, and sends one choice", async () => {
    const setEffort = vi.fn(async (_: string) => {});
    transport = server.transport({ setEffort });
    await show();
    fireEvent.click(row().getByRole("button", { name: MODEL }));
    await tick();
    const panel = within(screen.getByRole("dialog", { name: C.modelTitle }));
    expect(panel.getByText("gpt-x")).toBeInTheDocument();
    expect(panel.queryByText("Low")).toBeNull(); // no room for every word: the ends and the chosen one
    fireEvent.change(panel.getByRole("slider"), { target: { value: "2" } });
    fireEvent.pointerUp(panel.getByRole("slider"));
    await tick();
    expect(setEffort.mock.calls).toEqual([["high"]]);
    expect(row().getByRole("button", { name: MODEL })).toHaveAttribute("aria-busy", "true");
  });

  it("a choice under way outlives turning the phone", async () => {
    const setEffort = vi.fn(() => new Promise<void>(() => {}));
    transport = server.transport({ setEffort });
    let turned = () => {};
    let phone = true;
    vi.stubGlobal("matchMedia", (query: string) => ({ get matches() { return phone && query.includes("max-width"); }, addEventListener: (_: string, fn: () => void) => { if (query.includes("max-width")) { const before = turned; turned = () => { before(); fn(); }; } }, removeEventListener() {} }));
    await show();
    fireEvent.click(row().getByRole("button", { name: MODEL }));
    await tick();
    fireEvent.change(screen.getByRole("slider"), { target: { value: "2" } });
    fireEvent.pointerUp(screen.getByRole("slider"));
    await tick();
    phone = false;
    act(() => turned());
    await tick();
    expect(row().getByRole("button", { name: "Effort Medium, change" })).toHaveAttribute("aria-busy", "true");
    expect(setEffort).toHaveBeenCalledTimes(1);
  });

  it("shows the model alone when nothing is known of effort", async () => {
    server.state = doc(1, { effort: null });
    await show();
    fireEvent.click(row().getByRole("button", { name: "Model gpt-x" }));
    await tick();
    expect(within(screen.getByRole("dialog", { name: C.modelTitle })).queryByRole("slider")).toBeNull();
  });
});

describe("the back arrow of a chat", () => {
  it("shows a dot and says how many wait", async () => {
    nav.waiting = 2;
    await show();
    expect(screen.getByRole("button", { name: "Back to overview, 2 waiting for you" })).toContainElement(screen.getByTestId("back-dot"));
  });

  it("shows none when nothing waits", async () => {
    await show();
    expect(screen.getByRole("button", { name: "Back to overview" })).toBeInTheDocument();
    expect(screen.queryByTestId("back-dot")).toBeNull();
  });
});
