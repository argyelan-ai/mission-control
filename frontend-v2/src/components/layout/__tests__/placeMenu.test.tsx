/**
 * The Files and Computer entries of the open chat's header menu (ADR-121):
 * only a chat with a computer of its own has them; a non-admin sees Files
 * only; without a place the phone keeps today's menu and the desktop shows
 * none. Files are read when the list opens and again when a turn ends while
 * it is open; pictures open in the viewer, everything else is saved under its
 * own name; turning off and the GitHub switch ask first and say every refusal.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import { chatRowTime, type ChatListEntry } from "@/lib/chatList";
import type { ChatPlace } from "@/lib/chatCore/types";

const nav = vi.hoisted(() => ({ pathname: "/chat", replace: vi.fn(), push: vi.fn() }));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: nav.replace, push: nav.push }),
  usePathname: () => nav.pathname,
  useSearchParams: () => new URLSearchParams(),
}));

const data = vi.hoisted(() => ({ recordChats: [] as Record<string, unknown>[] }));
const calls = vi.hoisted(() => ({
  updateChat: vi.fn(),
  deleteChat: vi.fn(),
  restoreChat: vi.fn(),
  clearChat: vi.fn(),
  unclearChat: vi.fn(),
  archiveGroup: vi.fn(),
  unarchiveGroup: vi.fn(),
  updateGroup: vi.fn(),
}));
const notify = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", () => ({
  api: {
    approvals: { list: vi.fn(async () => []) },
    tasks: { list: vi.fn(async () => []) },
    agents: { listDockerSessions: vi.fn(async () => []), listHostSessions: vi.fn(async () => []) },
    groups: { list: vi.fn(async () => []), archive: calls.archiveGroup, unarchive: calls.unarchiveGroup, update: calls.updateGroup },
    heads: { list: vi.fn(async () => ({ runs: [] })) },
    chatRecord: {
      listChats: vi.fn(async () => ({ chats: data.recordChats, enabled: true, coreOn: true })),
      updateChat: calls.updateChat,
      deleteChat: calls.deleteChat,
      restoreChat: calls.restoreChat,
      clearChat: calls.clearChat,
      unclearChat: calls.unclearChat,
    },
  },
}));

const user = vi.hoisted(() => ({ current: { id: "u1", role: "admin" } as null | { id: string; role: string } }));
vi.mock("@/lib/store", () => {
  const state = {
    activeBoardId: "board-1",
    get currentUser() {
      return user.current;
    },
  };
  return {
    useAppStore: Object.assign((sel?: (s: typeof state) => unknown) => (sel ? sel(state) : state), { setState: () => {} }),
    useNotificationStore: { getState: () => ({ addNotification: notify }) },
  };
});

import { ChatMoreMenu } from "../ChatMoreMenu";

type Reply = { status?: number; body?: unknown };
type Seen = { path: string; method: string; body?: string; auth?: string };

let seen: Seen[];
let answer: (path: string, init?: RequestInit) => Reply | Promise<Reply>;
const savedFetch = globalThis.fetch;
const createObjectURL = vi.fn(() => "blob:place");
const revokeObjectURL = vi.fn();
const originalCreate = Object.getOwnPropertyDescriptor(URL, "createObjectURL");
const originalRevoke = Object.getOwnPropertyDescriptor(URL, "revokeObjectURL");
let downloads: { download: string; href: string }[];

const toResponse = ({ status = 200, body = "" }: Reply): Response =>
  ({
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers(),
    text: async () => (typeof body === "string" ? body : JSON.stringify(body)),
    blob: async () => new Blob([typeof body === "string" ? body : JSON.stringify(body)]),
  }) as unknown as Response;

const pathOf = (url: string) => new URL(url, "http://local").pathname;

const iso = (h: number) => new Date(2026, 11, 26, h, 5, 0).toISOString();
const further: ChatListEntry = {
  key: "chat:c1",
  kind: "agent",
  id: "a1",
  title: "Work",
  at: iso(9),
  state: "idle",
  href: "/chat?id=c1",
  chatId: "c1",
  ordinal: 2,
};
const main = { ...further, key: "agent:a1", id: "a1", title: "Recipe", href: "/sessions?agent=a1", chatId: undefined, ordinal: undefined };

const place = (more: Partial<ChatPlace> = {}): ChatPlace => ({
  state: "on",
  waiting: 0,
  full: null,
  working: null,
  disk: null,
  github: false,
  renewedAt: null,
  installing: null,
  ...more,
});

const listPath = "/api/v1/chat-record/chats/c1/computer/files";
const file = (path: string, size: number, modified: string) => ({ path, size, modified });

function setPhone(phone: boolean) {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: (q: string) => ({
      matches: phone && q.includes("max-width"),
      media: q,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    }),
  });
}

function mount(entry: ChatListEntry, at: ChatPlace | null, turnEnd = 0) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ui = (p: ChatPlace | null, t = turnEnd) => (
    <QueryClientProvider client={client}>
      <ChatMoreMenu entry={entry} chatId="c1" place={p} turnEnd={t} />
    </QueryClientProvider>
  );
  const view = render(ui(at, turnEnd));
  return { view, rerender: (p: ChatPlace | null, t = turnEnd) => view.rerender(ui(p, t)) };
}

const listCalls = () => seen.filter((c) => c.method === "GET" && c.path === listPath).length;

async function openMenu() {
  await userEvent.click(await screen.findByTestId("chat-header-more"));
  return screen.findByTestId("chat-row-menu");
}

async function openFiles() {
  const menu = await openMenu();
  await userEvent.click(within(menu).getByRole("menuitem", { name: /^Files/ }));
  const dialog = await screen.findByRole("dialog", { name: "Files" });
  await waitFor(() => expect(screen.getByTestId("chat-row-page-back")).toHaveFocus());
  return dialog;
}

async function openComputer() {
  const menu = await openMenu();
  await userEvent.click(within(menu).getByRole("menuitem", { name: /^Computer/ }));
  return screen.findByRole("dialog", { name: "Computer of this chat" });
}

beforeEach(() => {
  setPhone(false);
  user.current = { id: "u1", role: "admin" };
  window.localStorage.clear();
  window.localStorage.setItem("mc_auth_token", "tok");
  nav.replace.mockReset();
  notify.mockReset();
  for (const f of Object.values(calls)) f.mockReset();
  calls.updateChat.mockResolvedValue({});
  data.recordChats = [
    { id: "c1", title: "Work", harness: "omp", legacyAgentId: "a1", agentDefault: false, archived: false, pinned: false, lastActivityAt: iso(10), createdAt: iso(9) },
    { id: "d1", title: "Recipe", harness: "omp", legacyAgentId: "a1", agentDefault: true, archived: false, pinned: false, lastActivityAt: iso(9), createdAt: iso(9) },
  ];
  seen = [];
  answer = (path) => {
    if (path === listPath) return { body: { files: [], truncated: false } };
    if (path.endsWith("/computer/off")) return { body: {} };
    if (path.endsWith("/computer/github")) return { body: { on: true } };
    return { body: {} };
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const path = pathOf(url);
      const headers = init?.headers as Record<string, string> | undefined;
      seen.push({ path, method: init?.method ?? "GET", body: typeof init?.body === "string" ? init.body : undefined, auth: headers?.Authorization });
      return toResponse(await answer(path, init));
    }),
  );
  createObjectURL.mockReset();
  createObjectURL.mockReturnValue("blob:place");
  revokeObjectURL.mockReset();
  Object.defineProperty(URL, "createObjectURL", { value: createObjectURL, configurable: true, writable: true });
  Object.defineProperty(URL, "revokeObjectURL", { value: revokeObjectURL, configurable: true, writable: true });
  downloads = [];
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    downloads.push({ download: this.download, href: this.href });
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  globalThis.fetch = savedFetch;
  vi.restoreAllMocks();
  if (originalCreate) Object.defineProperty(URL, "createObjectURL", originalCreate);
  else delete (URL as unknown as { createObjectURL?: unknown }).createObjectURL;
  if (originalRevoke) Object.defineProperty(URL, "revokeObjectURL", originalRevoke);
  else delete (URL as unknown as { revokeObjectURL?: unknown }).revokeObjectURL;
});

describe("header menu without a computer", () => {
  it("phone keeps today's menu and asks for no files", async () => {
    setPhone(true);
    mount(further, null);
    const sheet = await (async () => {
      await userEvent.click(await screen.findByTestId("chat-header-more"));
      return screen.findByTestId("chat-row-sheet");
    })();
    const items = within(sheet).getAllByRole("menuitem");
    expect(items.map((b) => b.getAttribute("data-action"))).toEqual(["rename", "pin", "archive", "delete"]);
    expect(within(sheet).queryByText("Files")).toBeNull();
    expect(within(sheet).queryByText("Computer")).toBeNull();
    expect(seen).toEqual([]);
  });

  it("desktop shows no header menu and asks for nothing", async () => {
    // First with a computer: the chat's own facts are read now, so the menu is
    // missing because of the place and not because nothing has arrived yet.
    const { rerender } = mount(further, place());
    const menu = await openMenu();
    await waitFor(() => expect(within(menu).getByRole("menuitem", { name: "Rename" })).toBeInTheDocument());
    seen.length = 0;
    rerender(null);
    expect(screen.queryByTestId("chat-header-more")).toBeNull();
    expect(seen).toEqual([]);
  });

  it("a viewer who is no admin sees Files only for a chat with a computer", async () => {
    user.current = { id: "u2", role: "operator" };
    answer = (path) => (path === listPath ? { body: { files: [], truncated: false } } : { body: {} });
    mount(further, place());
    const menu = await openMenu();
    expect(within(menu).queryByRole("menuitem", { name: /^Computer/ })).toBeNull();
    const filesItem = within(menu).getByRole("menuitem", { name: /^Files/ });
    await userEvent.click(filesItem);
    const dialog = await screen.findByRole("dialog", { name: "Files" });
    expect(within(dialog).getByText(en.conversation.computerFiles.empty)).toBeInTheDocument();
    expect(within(dialog).queryByRole("switch")).toBeNull();
  });
});

describe("header menu with a computer", () => {
  it("desktop shows the menu with Files (count) and Computer (state word) between Pin and Archive", async () => {
    answer = (path) =>
      path === listPath
        ? {
            body: {
              files: [
                file("notes.txt", 12, new Date().toISOString()),
                file("reports/q4.txt", 2048, new Date().toISOString()),
              ],
              truncated: false,
            },
          }
        : { body: {} };
    mount(further, place({ state: "on" }));
    const button = await screen.findByTestId("chat-header-more");
    expect(seen).toEqual([]);
    await userEvent.click(button);
    const menu = await screen.findByTestId("chat-row-menu");
    expect(within(menu).getAllByRole("menuitem").map((b) => b.getAttribute("data-action") ?? b.getAttribute("data-extra"))).toEqual([
      "rename",
      "pin",
      "files",
      "computer",
      "archive",
      "delete",
    ]);
    await waitFor(() => expect(within(menu).getByRole("menuitem", { name: /^Files/ })).toHaveTextContent("2"));
    expect(within(menu).getByRole("menuitem", { name: /^Computer/ })).toHaveTextContent("On");
    expect(within(menu).getByRole("menuitem", { name: /^Computer/ })).toHaveTextContent("Computer");
    expect(listCalls()).toBe(1);
    expect(seen[0].auth).toBe("Bearer tok");
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("chat-row-menu")).toBeNull());
    expect(button).toHaveFocus();
  });

  it("main chat: the extras stand after Pin, before Clear history", async () => {
    mount(main, place({ state: "paused" }));
    const menu = await openMenu();
    expect(within(menu).getAllByRole("menuitem").map((b) => b.getAttribute("data-action") ?? b.getAttribute("data-extra"))).toEqual([
      "pin",
      "files",
      "computer",
      "clear",
    ]);
    expect(within(menu).getByRole("menuitem", { name: /^Computer/ })).toHaveTextContent("Asleep");
  });

  it("files page: newest first, nested folder, size and time, truncated line; back returns focus to the entry, Esc closes", async () => {
    const day = new Date();
    day.setHours(10, 5, 0, 0);
    const modified = day.toISOString();
    answer = (path) =>
      path === listPath
        ? {
            body: {
              files: [file("notes.txt", 12, modified), file("reports/q4 é#?.txt", 2048, modified)],
              truncated: true,
            },
          }
        : { body: {} };
    mount(further, place());
    const dialog = await openFiles();
    const rows = Array.from(dialog.querySelectorAll<HTMLElement>("button[data-file]"));
    expect(rows.map((r) => r.getAttribute("data-file"))).toEqual(["notes.txt", "reports/q4 é#?.txt"]);
    expect(rows[0]).toHaveTextContent("notes.txt");
    expect(rows[0]).toHaveTextContent("12 B");
    expect(rows[0]).toHaveTextContent(chatRowTime(modified, "en", new Date()) ?? "");
    expect(rows[1]).toHaveTextContent("q4 é#?.txt");
    expect(rows[1]).toHaveTextContent("reports");
    expect(rows[1]).toHaveTextContent("2.0 KB");
    expect(within(dialog).getByText(en.conversation.computerFiles.truncated)).toBeInTheDocument();

    await userEvent.click(within(dialog).getByTestId("chat-row-page-back"));
    const menu = await screen.findByTestId("chat-row-menu");
    expect(within(menu).getByRole("menuitem", { name: /^Files/ })).toBeInTheDocument();
    await waitFor(() => expect(menu.querySelector('[data-extra="files"]')).toHaveFocus());
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("chat-row-menu")).toBeNull());
  });

  it("Escape on a page returns to the entries, a second Escape closes the menu", async () => {
    mount(further, place());
    await openFiles();
    await userEvent.keyboard("{Escape}");
    const menu = await screen.findByTestId("chat-row-menu");
    await waitFor(() => expect(menu.querySelector('[data-extra="files"]')).toHaveFocus());
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("chat-row-menu")).toBeNull());
  });

  it("files page: empty folder says so; a refusal says why", async () => {
    mount(further, place());
    const dialog = await openFiles();
    await waitFor(() => expect(within(dialog).getByText(en.conversation.computerFiles.empty)).toBeInTheDocument());
    expect(within(dialog).getByText(en.conversation.computerFiles.emptyHint)).toBeInTheDocument();

    cleanup();
    answer = (path) => (path === listPath ? { status: 409, body: { detail: { reason: "no_computer" } } } : { body: {} });
    mount(further, place());
    await openMenu();
    await userEvent.click(screen.getByRole("menuitem", { name: /^Files/ }));
    const failed = await screen.findByRole("dialog", { name: "Files" });
    await waitFor(() => expect(within(failed).getByText(en.conversation.reason.no_computer)).toBeInTheDocument());
  });

  it("a file is saved under its own name with the token; html is a download, never shown; an unknown file reloads the list", async () => {
    answer = (path) => {
      if (path === listPath) {
        return { body: { files: [file("a b/é#?.txt", 2048, new Date().toISOString()), file("page.html", 5, new Date().toISOString())], truncated: false } };
      }
      if (path === "/api/v1/chat-record/chats/c1/computer/files/a%20b/%C3%A9%23%3F.txt") return { body: "hello" };
      if (path === "/api/v1/chat-record/chats/c1/computer/files/page.html") return { status: 404, body: { detail: { reason: "file_unknown" } } };
      return { body: {} };
    };
    mount(further, place());
    const dialog = await openFiles();
    const row = (path: string) => dialog.querySelector<HTMLButtonElement>(`button[data-file="${path}"]`)!;
    await userEvent.click(row("a b/é#?.txt"));
    await waitFor(() => expect(downloads).toHaveLength(1));
    expect(downloads[0]).toEqual({ download: "é#?.txt", href: "blob:place" });
    const bytes = seen.find((c) => c.path.includes("/computer/files/a%20b/"));
    expect(bytes).toMatchObject({ method: "GET", auth: "Bearer tok" });
    expect(bytes?.path).toBe("/api/v1/chat-record/chats/c1/computer/files/a%20b/%C3%A9%23%3F.txt");

    const before = listCalls();
    await userEvent.click(row("page.html"));
    await waitFor(() => expect(within(dialog).getByText(en.conversation.reason.file_unknown)).toBeInTheDocument());
    expect(screen.queryByRole("dialog", { name: "page.html" })).toBeNull();
    expect(downloads).toHaveLength(1);
    await waitFor(() => expect(listCalls()).toBe(before + 1));
    expect(downloads).toHaveLength(1);
  });

  it("a picture opens in the viewer; svg is a download", async () => {
    answer = (path) => {
      if (path === listPath) {
        return { body: { files: [file("pics/shot.png", 3, new Date().toISOString()), file("diagram.svg", 4, new Date().toISOString())], truncated: false } };
      }
      if (path === "/api/v1/chat-record/chats/c1/computer/files/pics/shot.png") return { body: "png" };
      if (path === "/api/v1/chat-record/chats/c1/computer/files/diagram.svg") return { body: "<svg/>" };
      return { body: {} };
    };
    mount(further, place());
    const dialog = await openFiles();
    await userEvent.click(dialog.querySelector('button[data-file="pics/shot.png"]')!);
    const viewer = await screen.findByRole("dialog", { name: "shot.png" });
    const img = await within(viewer).findByRole("img", { name: "shot.png" });
    expect(img).toHaveAttribute("src", "blob:place");
    const got = seen.find((c) => c.path === "/api/v1/chat-record/chats/c1/computer/files/pics/shot.png");
    expect(got).toMatchObject({ auth: "Bearer tok" });
    await userEvent.click(within(viewer).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "shot.png" })).toBeNull());
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:place");

    await userEvent.click(dialog.querySelector('button[data-file="diagram.svg"]')!);
    await waitFor(() => expect(downloads).toHaveLength(1));
    expect(downloads[0].download).toBe("diagram.svg");
    expect(screen.queryByRole("dialog", { name: "diagram.svg" })).toBeNull();
  });

  it("reads the list again when a turn ends while the Files page is open — and not by polling", async () => {
    const { rerender } = mount(further, place(), 0);
    await openFiles();
    await waitFor(() => expect(listCalls()).toBe(1));
    await new Promise((r) => setTimeout(r, 60));
    expect(listCalls()).toBe(1);
    rerender(place(), 1);
    await waitFor(() => expect(listCalls()).toBe(2));
  });
});

describe("computer page", () => {
  it("shows the state word with its sentence, the GitHub switch and Turn off now", async () => {
    mount(further, place({ state: "on", github: false }));
    const page = await openComputer();
    expect(within(page).getByText("On")).toBeInTheDocument();
    expect(within(page).getByTestId("computer-on-dot")).toBeInTheDocument();
    expect(within(page).getByText("Sleeps by itself when it is quiet")).toBeInTheDocument();
    expect(within(page).getByText("GitHub access")).toBeInTheDocument();
    expect(within(page).getByText("Only for this chat")).toBeInTheDocument();
    const sw = within(page).getByRole("switch", { name: "GitHub access" });
    expect(sw).toHaveAttribute("aria-checked", "false");
    expect(within(page).getByTestId("computer-turn-off")).toHaveTextContent("Turn off now");
    expect(within(page).getByTestId("computer-turn-off")).toHaveTextContent("Files and chat stay");
  });

  it("the green dot stands only for a computer that is on", async () => {
    for (const state of ["new", "starting", "paused", "off", "failed"] as const) {
      cleanup();
      mount(further, place({ state }));
      const page = await openComputer();
      expect(within(page).queryByTestId("computer-on-dot")).toBeNull();
    }
  });

  it("turning on GitHub for a computer that may hold programs asks first; Cancel sends nothing, Change sends it", async () => {
    const { rerender } = mount(further, place({ state: "on", github: false }));
    const page = await openComputer();
    const sw = within(page).getByRole("switch", { name: "GitHub access" });
    await userEvent.click(sw);
    expect(within(page).getByText("Installed programs are removed. Files and chat stay.")).toBeInTheDocument();
    expect(seen.filter((c) => c.path.endsWith("/computer/github"))).toEqual([]);

    await userEvent.click(within(page).getByRole("button", { name: "Cancel" }));
    expect(within(page).queryByText("Installed programs are removed. Files and chat stay.")).toBeNull();
    expect(seen.filter((c) => c.path.endsWith("/computer/github"))).toEqual([]);
    expect(sw).toHaveAttribute("aria-checked", "false");

    await userEvent.click(sw);
    await userEvent.click(within(page).getByRole("button", { name: "Change" }));
    await waitFor(() => expect(seen.filter((c) => c.path.endsWith("/computer/github"))).toHaveLength(1));
    const posted = seen.find((c) => c.path.endsWith("/computer/github"))!;
    expect(posted).toMatchObject({ method: "POST", body: JSON.stringify({ on: true }) });
    await waitFor(() => expect(sw).toBeEnabled());
    expect(sw).toHaveAttribute("aria-checked", "false"); // not yet: the chat's state has not said so
    expect(within(page).getByText("On")).toBeInTheDocument();
    rerender(place({ state: "starting", github: true }));
    expect(sw).toHaveAttribute("aria-checked", "true");
    expect(within(page).getByText("Starting")).toBeInTheDocument();
    expect(within(page).queryByText("Installed programs are removed. Files and chat stay.")).toBeNull();
  });

  it("a new chat's switch changes at once without asking", async () => {
    mount(further, place({ state: "new", github: false }));
    const page = await openComputer();
    await userEvent.click(within(page).getByRole("switch", { name: "GitHub access" }));
    await waitFor(() => expect(seen.filter((c) => c.path.endsWith("/computer/github"))).toHaveLength(1));
    expect(within(page).queryByText("Installed programs are removed. Files and chat stay.")).toBeNull();
  });

  it("Turn off now cannot be pressed twice; off appears and the row goes away", async () => {
    let release!: () => void;
    const pending = new Promise<void>((resolve) => {
      release = resolve;
    });
    answer = (path) => {
      if (path.endsWith("/computer/off")) {
        return pending.then(() => ({ body: {} }));
      }
      return { body: {} };
    };
    const { rerender } = mount(further, place({ state: "on" }));
    const page = await openComputer();
    const off = within(page).getByTestId("computer-turn-off");
    await userEvent.click(off);
    await waitFor(() => expect(off).toBeDisabled());
    expect(off).toHaveTextContent("Turning off …");
    fireEvent.click(off);
    expect(seen.filter((c) => c.path.endsWith("/computer/off"))).toHaveLength(1);
    release();
    await waitFor(() => expect(off).toBeEnabled());
    rerender(place({ state: "off" }));
    await waitFor(() => expect(within(page).getByText("Off")).toBeInTheDocument());
    expect(within(page).queryByTestId("computer-turn-off")).toBeNull();
    expect(within(page).queryByTestId("computer-on-dot")).toBeNull();
    expect(within(page).getByText("Starts with your next message")).toBeInTheDocument();
  });

  it.each(["turn_running", "install_running", "agent_busy", "place_deferred"] as const)("Turn off now shows why it was refused: %s", async (code) => {
    answer = (path) => {
      if (path.endsWith("/computer/off")) return { status: 409, body: { detail: { reason: code } } };
      if (path === listPath) return { body: { files: [], truncated: false } };
      return { body: {} };
    };
    mount(further, place({ state: "on" }));
    const page = await openComputer();
    await userEvent.click(within(page).getByTestId("computer-turn-off"));
    await waitFor(() => expect(within(page).getByRole("alert")).toHaveTextContent(en.conversation.reason[code]));
    expect(within(page).getByText("On")).toBeInTheDocument();
  });

  it("a refused GitHub switch says why and keeps its old value", async () => {
    answer = (path) => {
      if (path.endsWith("/computer/github")) return { status: 409, body: { detail: { reason: "turn_running" } } };
      return { body: {} };
    };
    mount(further, place({ state: "new", github: false }));
    const page = await openComputer();
    const sw = within(page).getByRole("switch", { name: "GitHub access" });
    await userEvent.click(sw);
    await waitFor(() => expect(within(page).getByRole("alert")).toHaveTextContent(en.conversation.reason.turn_running));
    expect(sw).toHaveAttribute("aria-checked", "false");
  });

  it("no connection is said as a refusal too", async () => {
    answer = (path) => {
      if (path.endsWith("/computer/off")) throw new TypeError("offline");
      return { body: {} };
    };
    mount(further, place({ state: "on" }));
    const page = await openComputer();
    await userEvent.click(within(page).getByTestId("computer-turn-off"));
    await waitFor(() => expect(within(page).getByRole("alert")).toHaveTextContent(en.conversation.reason.no_connection));
  });

  it("a switched-off or gone computer offers neither switch", async () => {
    for (const [state, word] of [["disabled", "Switched off"], ["gone", "Gone"]] as const) {
      cleanup();
      mount(further, place({ state }));
      const page = await openComputer();
      expect(within(page).getByText(word)).toBeInTheDocument();
      expect(within(page).queryByRole("switch")).toBeNull();
      expect(within(page).queryByTestId("computer-turn-off")).toBeNull();
    }
  });

  it("a paused computer can be turned off and its GitHub switch asks first", async () => {
    mount(further, place({ state: "paused", github: true }));
    const page = await openComputer();
    expect(within(page).getByText("Asleep")).toBeInTheDocument();
    expect(within(page).getByText("Wakes at once with your next message")).toBeInTheDocument();
    expect(within(page).getByRole("switch", { name: "GitHub access" })).toHaveAttribute("aria-checked", "true");
    expect(within(page).getByTestId("computer-turn-off")).toBeInTheDocument();
    expect(within(page).queryByTestId("computer-on-dot")).toBeNull();
    await userEvent.click(within(page).getByRole("switch", { name: "GitHub access" }));
    expect(within(page).getByText("Installed programs are removed. Files and chat stay.")).toBeInTheDocument();
  });

  it("says that programs are being installed", async () => {
    mount(further, place({ state: "on", installing: { since: new Date().toISOString() } }));
    const page = await openComputer();
    expect(within(page).getByText(en.conversation.place.installing)).toBeInTheDocument();
  });
});
