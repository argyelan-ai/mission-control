/**
 * `/chat?id=` — the new chat view's page. A chat in the core opens here; any
 * other chat goes on to where it always opened; anything that cannot be
 * shown is said in words, never an empty page.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, renderHook, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { api, type RecordChat } from "@/lib/api";

const nav = vi.hoisted(() => ({ search: "", replaced: [] as string[], pushed: [] as string[], calls: [] as string[], backs: 0, lands: true }));
vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(nav.search),
  usePathname: () => "/chat",
  useRouter: () => ({
    // Like the app router: the address changes once the replace lands
    // (unless a test holds it back).
    replace: (url: string) => void (nav.replaced.push(url), nav.calls.push(`replace ${url}`), nav.lands && window.history.replaceState(null, "", url)),
    push: (url: string) => void (nav.pushed.push(url), nav.calls.push(`push ${url}`)),
    back: () => void nav.backs++,
  }),
}));
vi.mock("@/components/layout/AppShell", () => ({
  default: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));
vi.mock("next/dynamic", () => ({
  default: () =>
    function ConversationStub({ chatId, onBack, onOpenChat }: { chatId: string; onBack: () => void; onOpenChat: (id: string) => void }) {
      return (
        <div data-testid="conversation-view" data-chat={chatId}>
          <input aria-label="Stub draft" />
          <button type="button" onClick={onBack}>Stub Back</button>
          <button type="button" onClick={() => onOpenChat("c-next")}>Stub Open</button>
        </div>
      );
    },
}));

import CoreChatPage from "../page";
import { forgetRoutes, noteRoute } from "@/lib/chatHistory";
import { useOpenChat } from "@/components/layout/useChatList";
import { RECORD_CHATS_QUERY_KEY } from "@/hooks/useChatSwitch";

const row = (over: Partial<RecordChat>): RecordChat =>
  ({ id: "c-1", title: "Lead", harness: "omp", model: null, legacyAgentId: "a1", agentDefault: false, nativeSessionId: null,
    pinned: false, archived: false, lastActivityAt: null, createdAt: null, core: true, ...over }) as RecordChat;

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return {
    ...render(
      <QueryClientProvider client={qc}>
        <CoreChatPage />
      </QueryClientProvider>,
    ),
    qc,
  };
}

describe("/chat — one chat in the new view", () => {
  beforeEach(() => {
    nav.search = "id=c-1";
    nav.replaced = [];
    nav.pushed = [];
    const store: Record<string, string> = {};
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      value: { getItem: (k: string) => store[k] ?? null, setItem: (k: string, v: string) => void (store[k] = v), removeItem: (k: string) => void delete store[k] },
    });
  });
  afterEach(() => vi.restoreAllMocks());

  it("a cached `core: false` while the list is read again (the chat moved into the core a moment ago): opening, then the new view — never sent back to today's view", async () => {
    let answer: (v: unknown) => void = () => {};
    vi.spyOn(api.chatRecord, "listChats").mockImplementation(() => new Promise((r) => { answer = r; }) as never);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(RECORD_CHATS_QUERY_KEY, { chats: [row({ core: false })], enabled: true, coreOn: true });
    render(
      <QueryClientProvider client={qc}>
        <CoreChatPage />
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("core-chat-loading")).toBeInTheDocument();
    await new Promise((r) => setTimeout(r, 50));
    expect(nav.replaced).toEqual([]);
    answer({ chats: [row({})], enabled: true, coreOn: true });
    expect(await screen.findByTestId("conversation-view")).toHaveAttribute("data-chat", "c-1");
    expect(nav.replaced).toEqual([]);
  });

  it.each([
    ["the re-read fails (503, a return to the window)", () => Promise.reject(new Error("API 503: down"))],
    ["the re-read lacks the chat for a moment", () => Promise.resolve({ chats: [], enabled: true, coreOn: true })],
    ["the re-read names it outside the core", () => Promise.resolve({ chats: [row({ core: false })], enabled: true, coreOn: true })],
  ])("an open chat in the core stays open when %s: the same view, the half-typed line still there", async (_name, again) => {
    const list = vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [row({})], enabled: true, coreOn: true });
    const user = userEvent.setup();
    const { qc } = renderPage();
    const view = await screen.findByTestId("conversation-view");
    await user.type(screen.getByLabelText("Stub draft"), "half a line");
    list.mockImplementation(again as never);
    await qc.refetchQueries({ queryKey: RECORD_CHATS_QUERY_KEY }).catch(() => {});
    await waitFor(() => expect(qc.getQueryState(RECORD_CHATS_QUERY_KEY)?.fetchStatus).toBe("idle"));
    expect(screen.queryByTestId("core-chat-list-failed")).toBeNull();
    expect(screen.getByTestId("conversation-view")).toBe(view);
    expect(screen.getByLabelText("Stub draft")).toHaveValue("half a line");
    expect(nav.replaced).toEqual([]);
  });

  it("a chat in the core opens in the new view; back leads to the chat list, `/new` to the next chat's door", async () => {
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [row({})], enabled: true, coreOn: true });
    const user = userEvent.setup();
    renderPage();
    const view = await screen.findByTestId("conversation-view");
    expect(view).toHaveAttribute("data-chat", "c-1");
    expect(screen.queryByTestId("core-chat-paused")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Stub Back" }));
    await user.click(screen.getByRole("button", { name: "Stub Open" }));
    // No list behind it (opened straight): back REPLACES the chat with the list — no chat/list/chat ping-pong.
    expect(nav.replaced).toEqual(["/chats"]);
    expect(nav.pushed).toEqual(["/chat?id=c-next"]);
    // "last chat" comes back to this agent (and from there through the door here)
    expect(JSON.parse(localStorage.getItem("mc-recent-chats") ?? "[]")[0]).toEqual({ kind: "agent", id: "a1" });
  });

  describe("history: the chat list is the entry behind the chat, as on the sessions page", () => {
    const phone = (on: boolean) =>
      Object.defineProperty(window, "matchMedia", { configurable: true, value: (q: string) => ({ matches: on && q.includes("max-width"), media: q }) });
    beforeEach(() => {
      nav.calls = [];
      nav.backs = 0;
      nav.lands = true;
      forgetRoutes(); // each case starts as a fresh document
      window.history.replaceState(null, "", "/");
      vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [row({})], enabled: true, coreOn: true });
    });
    afterEach(() => {
      delete (window as { matchMedia?: unknown }).matchMedia;
    });

    it("phone, entered from outside (nothing of the app behind): the list is written beneath without a navigation, then back goes to it", async () => {
      phone(true);
      nav.search = "id=c-1&enter=1&msg=e-4";
      window.history.replaceState({ __NA: true }, "", "/chat?id=c-1&enter=1&msg=e-4");
      const before = window.history.length;
      const user = userEvent.setup();
      renderPage();
      await screen.findByTestId("conversation-view");
      // One entry more and the address without the marker — but no router
      // navigation: nothing renders the list in between (no jump).
      await waitFor(() => expect(window.history.length).toBe(before + 1));
      expect(window.location.pathname + window.location.search).toBe("/chat?id=c-1&msg=e-4");
      expect(nav.calls).toEqual([]);
      await user.click(screen.getByRole("button", { name: "Stub Back" }));
      expect(nav.backs).toBe(1);
    });

    it("phone, opened from the list: back goes back to it (like the swipe), no second list entry", async () => {
      phone(true);
      noteRoute("/chats");
      nav.search = "id=c-1&enter=1";
      const user = userEvent.setup();
      renderPage();
      await screen.findByTestId("conversation-view");
      await waitFor(() => expect(nav.calls).toEqual(["replace /chat?id=c-1"]));
      await user.click(screen.getByRole("button", { name: "Stub Back" }));
      expect(nav.backs).toBe(1);
      expect(nav.calls).toEqual(["replace /chat?id=c-1"]);
    });

    it("phone, a link inside the app (a page of the app behind): no list beneath, only the marker goes; back returns where the person came from", async () => {
      phone(true);
      noteRoute("/runtimes");
      nav.search = "id=c-1&enter=1";
      window.history.replaceState({ __NA: true }, "", "/chat?id=c-1&enter=1");
      const before = window.history.length;
      const user = userEvent.setup();
      renderPage();
      await screen.findByTestId("conversation-view");
      await waitFor(() => expect(nav.calls).toEqual(["replace /chat?id=c-1"]));
      expect(window.history.length).toBe(before);
      await user.click(screen.getByRole("button", { name: "Stub Back" }));
      expect(nav.backs).toBe(1);
      expect(nav.calls).toEqual(["replace /chat?id=c-1"]);
    });

    it("desktop, a link inside the app: only the marker goes; back returns where the person came from", async () => {
      phone(false);
      noteRoute("/home");
      nav.search = "id=c-1&enter=1";
      const user = userEvent.setup();
      renderPage();
      await screen.findByTestId("conversation-view");
      await waitFor(() => expect(nav.calls).toEqual(["replace /chat?id=c-1"]));
      await user.click(screen.getByRole("button", { name: "Stub Back" }));
      expect(nav.backs).toBe(1);
      expect(nav.calls).toEqual(["replace /chat?id=c-1"]);
    });

    it("desktop, entered from outside (nothing behind): only the marker goes; back replaces the chat with the list", async () => {
      phone(false);
      nav.search = "id=c-1&enter=1";
      const user = userEvent.setup();
      renderPage();
      await screen.findByTestId("conversation-view");
      await waitFor(() => expect(nav.calls).toEqual(["replace /chat?id=c-1"]));
      await user.click(screen.getByRole("button", { name: "Stub Back" }));
      expect(nav.backs).toBe(0);
      expect(nav.calls).toEqual(["replace /chat?id=c-1", "replace /chats"]);
    });

    it("desktop, entered from outside, once the marker is gone from the address: its own old address is no page behind", async () => {
      phone(false);
      nav.search = "id=c-1&enter=1";
      const user = userEvent.setup();
      const view = renderPage();
      await waitFor(() => expect(nav.calls).toEqual(["replace /chat?id=c-1"]));
      nav.search = "id=c-1"; // the replace landed
      view.rerender(<QueryClientProvider client={view.qc}><CoreChatPage /></QueryClientProvider>);
      await user.click(await screen.findByRole("button", { name: "Stub Back" }));
      expect(nav.backs).toBe(0);
      expect(nav.calls).toEqual(["replace /chat?id=c-1", "replace /chats"]);
    });
  });

  it("an agent's own chat in the core marks its own row in the list (there it is a chat like any other)", async () => {
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [row({ id: "c-1", agentDefault: true })], enabled: true, coreOn: true });
    const { result } = renderHook(() => useOpenChat());
    renderPage();
    await screen.findByTestId("conversation-view");
    await waitFor(() => expect(result.current).toBe("c-1"));
  });

  it("a chat NOT in the core goes on to today's view — a further chat with `&chat=`, an agent's own chat as the agent", async () => {
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({
      chats: [row({ core: false }), row({ id: "d-1", agentDefault: true, core: false })],
      enabled: true,
    });
    const first = renderPage();
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=a1&chat=c-1"]));
    expect(screen.queryByTestId("conversation-view")).toBeNull();
    expect(screen.getByTestId("core-chat-loading")).toHaveTextContent("Opening the chat…");
    first.unmount();
    nav.search = "id=d-1";
    renderPage();
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=a1&chat=c-1", "/sessions?agent=a1"]));
  });

  it("the core switched off: the chat is still shown, and the page adds no line of its own (the view says it under its header, from the entries' state.paused — two lines would stand there)", async () => {
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [row({ paused: true })], enabled: true, coreOn: false });
    renderPage();
    expect(await screen.findByTestId("conversation-view")).toBeInTheDocument();
    expect(screen.queryByTestId("core-chat-paused")).toBeNull();
    expect(screen.queryByText(/switched off right now/)).toBeNull();
  });

  it("never an empty page: an unknown chat, a list that cannot be read (with try again), no id", async () => {
    const list = vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [row({ id: "other" })], enabled: true });
    const a = renderPage();
    expect(await screen.findByTestId("core-chat-not-found")).toHaveTextContent("This chat isn't here. It may have been deleted.");
    expect(screen.getByRole("link", { name: "All chats" })).toHaveAttribute("href", "/sessions?all=1");
    a.unmount();

    list.mockRejectedValueOnce(new Error("API 500: down"));
    const user = userEvent.setup();
    const b = renderPage();
    expect(await screen.findByTestId("core-chat-list-failed")).toHaveTextContent("the chat list can't be read");
    list.mockResolvedValueOnce({ chats: [row({})], enabled: true, coreOn: true });
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByTestId("conversation-view")).toBeInTheDocument();
    b.unmount();

    nav.search = "";
    renderPage();
    expect(await screen.findByTestId("core-chat-not-found")).toBeInTheDocument();
  });

  it("a chat made a moment ago, the list in the cache older: 'Opening the chat…' while it is read again, never 'not here'", async () => {
    nav.search = "id=c-new";
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(RECORD_CHATS_QUERY_KEY, { chats: [], enabled: true, coreOn: true });
    let release: (v: unknown) => void = () => {};
    vi.spyOn(api.chatRecord, "listChats").mockImplementation(() => new Promise((r) => { release = r; }) as never);
    render(<QueryClientProvider client={qc}><CoreChatPage /></QueryClientProvider>);
    expect(await screen.findByTestId("core-chat-loading")).toBeInTheDocument();
    expect(screen.queryByTestId("core-chat-not-found")).toBeNull();
    release({ chats: [row({ id: "c-new" })], enabled: true, coreOn: true });
    expect(await screen.findByTestId("conversation-view")).toHaveAttribute("data-chat", "c-new");
  });

  it("a chat of no agent outside the core has no other view: said, not blank", async () => {
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [row({ core: false, legacyAgentId: null })], enabled: true });
    renderPage();
    expect(await screen.findByTestId("core-chat-no-place")).toHaveTextContent("This chat can't be opened here.");
    expect(nav.replaced).toEqual([]);
  });
});
