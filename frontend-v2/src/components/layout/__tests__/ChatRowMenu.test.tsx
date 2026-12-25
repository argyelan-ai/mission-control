/**
 * Row actions of the chat list (operator 28.11.2026: chats could not be
 * deleted from the list). Pins: which actions each row kind offers (further
 * chat: all four, Delete last; the agent's main chat: pin and "Clear
 * history" — never Delete; groups: rename + archive; heads: no menu), Delete
 * asks once and then offers an undo that restores the chat, Clear history
 * asks once, keeps the row, offers an undo and refuses politely while the
 * agent works, a pin moves the row into "Pinned", a long press opens the
 * sheet on the phone.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.hoisted(() => {
  const mem: Record<string, string> = {};
  Object.defineProperty(globalThis, "localStorage", {
    value: {
      getItem: (k: string) => mem[k] ?? null,
      setItem: (k: string, v: string) => { mem[k] = v; },
      removeItem: (k: string) => { delete mem[k]; },
      clear: () => { for (const k of Object.keys(mem)) delete mem[k]; },
    },
    configurable: true,
    writable: true,
  });
});

const nav = vi.hoisted(() => ({ pathname: "/models", replace: vi.fn() }));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: nav.replace, push: vi.fn() }),
  usePathname: () => nav.pathname,
  useSearchParams: () => new URLSearchParams(),
}));

const iso = (dayOffset: number, h: number) => {
  const d = new Date();
  d.setDate(d.getDate() + dayOffset);
  d.setHours(h, 5, 0, 0);
  return d.toISOString();
};

const data = vi.hoisted(() => ({
  hostAgents: [] as unknown[],
  groups: [] as unknown[],
  recordChats: [] as Record<string, unknown>[],
  coreOn: false,
}));
const calls = vi.hoisted(() => ({
  deleteChat: vi.fn(),
  restoreChat: vi.fn(),
  updateChat: vi.fn(),
  archiveGroup: vi.fn(),
  clearChat: vi.fn(),
  unclearChat: vi.fn(),
}));
const notify = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", () => ({
  api: {
    approvals: { list: vi.fn(async () => []) },
    tasks: { list: vi.fn(async () => []) },
    agents: {
      listDockerSessions: vi.fn(async () => []),
      listHostSessions: vi.fn(async () => data.hostAgents),
    },
    groups: {
      list: vi.fn(async () => data.groups),
      archive: calls.archiveGroup,
      unarchive: vi.fn(async () => ({})),
      update: vi.fn(async () => ({})),
    },
    heads: { list: vi.fn(async () => ({ runs: [] })) },
    chatRecord: {
      listChats: vi.fn(async () => ({ chats: data.recordChats, enabled: true, coreOn: data.coreOn })),
      deleteChat: calls.deleteChat,
      restoreChat: calls.restoreChat,
      updateChat: calls.updateChat,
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
    useAppStore: Object.assign((sel?: (s: typeof state) => unknown) => (sel ? sel(state) : state), {
      setState: () => {},
    }),
    useNotificationStore: { getState: () => ({ addNotification: notify }) },
  };
});

import { ChatList } from "../ChatList";
import { dismissUndoToast, rowMenuItems, UNDO_MS } from "../ChatRowMenu";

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

function wrap() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ChatList />
    </QueryClientProvider>,
  );
}

const row = (key: string) =>
  screen.getAllByTestId("chat-list-row").find((r) => r.getAttribute("data-chat") === key)!;
const more = (key: string) => within(row(key).parentElement as HTMLElement).queryByTestId("chat-row-more");
const menuActions = () =>
  within(screen.getByRole("menu")).getAllByRole("menuitem").map((b) => b.getAttribute("data-action"));

beforeEach(() => {
  setPhone(false);
  nav.replace.mockReset();
  user.current = { id: "u1", role: "admin" };
  act(() => dismissUndoToast());
  for (const f of Object.values(calls)) f.mockReset();
  calls.deleteChat.mockResolvedValue({});
  calls.restoreChat.mockResolvedValue({});
  calls.updateChat.mockResolvedValue({});
  calls.archiveGroup.mockResolvedValue({});
  calls.clearChat.mockResolvedValue({ id: "d-1", clearedAt: "2026-11-28T12:00:00+00:00", previousClearedAt: null });
  calls.unclearChat.mockResolvedValue({});
  notify.mockReset();
  data.hostAgents = [
    { id: "a1", name: "Recipe rework", status: "idle", last_task_activity_at: iso(0, 9), last_seen_at: new Date().toISOString() },
    { id: "a2", name: "Bench video", status: "idle", last_task_activity_at: iso(0, 8), last_seen_at: new Date().toISOString() },
  ];
  data.groups = [{ id: "g1", name: "Launch room", status: "idle", created_at: iso(0, 7), last_message: null }];
  data.coreOn = false;
  data.recordChats = [
    { id: "d-1", title: "Recipe rework", legacyAgentId: "a1", agentDefault: true, archived: false, pinned: false, lastActivityAt: iso(0, 9) },
    { id: "c-2", title: "Recipe rework", harness: "omp", legacyAgentId: "a1", agentDefault: false, archived: false, pinned: false, lastActivityAt: iso(0, 10), createdAt: iso(0, 9) },
  ];
});

describe("row menu items per chat kind", () => {
  it("further chat: rename, pin, archive, delete — delete last", () => {
    expect(rowMenuItems("further", false)).toEqual(["rename", "pin", "archive", "delete"]);
    expect(rowMenuItems("further", true)).toEqual(["rename", "unpin", "archive", "delete"]);
  });
  it("main chat: pin and clear history — no rename, no archive, no delete", () => {
    expect(rowMenuItems("main", false)).toEqual(["pin", "clear"]);
    expect(rowMenuItems("main", true)).toEqual(["unpin", "clear"]);
  });
  it("only the main chat offers clear history", () => {
    expect(rowMenuItems("further", false)).not.toContain("clear");
    expect(rowMenuItems("group", false)).not.toContain("clear");
  });
  it("group: rename and archive only", () => {
    expect(rowMenuItems("group", false)).toEqual(["rename", "archive"]);
  });
});

describe("chat list row menu", () => {
  it("offers each row its own actions; the main chat offers clear history instead of delete", async () => {
    wrap();
    await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));

    await userEvent.click(more("chat:c-2")!);
    expect(menuActions()).toEqual(["rename", "pin", "archive", "delete"]);
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());

    await userEvent.click(more("agent:a1")!);
    expect(menuActions()).toEqual(["pin", "clear"]);
    // The old dimmed "can't be deleted" line is gone — clear replaces it.
    expect(screen.queryByTestId("chat-row-main-note")).toBeNull();
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());

    await userEvent.click(more("group:g1")!);
    expect(menuActions()).toEqual(["rename", "archive"]);
    await userEvent.keyboard("{Escape}");
  });

  it("touch devices: every row shows its tappable '…' and keeps its time visible, not only the open chat", async () => {
    setPhone(true);
    wrap();
    await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
    // No row is open here (pathname /models) — the "…" used to be hidden and
    // untappable on all of them on a phone, which has no hover.
    for (const key of ["chat:c-2", "agent:a1", "group:g1"]) {
      expect(row(key).getAttribute("aria-current")).toBeNull();
      const cls = more(key)!.className.split(/\s+/);
      expect(cls).toContain("[@media(hover:none)]:opacity-100");
      expect(cls).toContain("[@media(hover:none)]:pointer-events-auto");
      // A 48px wide button over the full 44px row height: tap target >= 44px.
      expect(cls).toContain("w-12");
      // The row leaves room so the time sits left of the "…", not under it.
      expect(row(key).className.split(/\s+/)).toContain("[@media(hover:none)]:pr-12");
    }
  });

  it("the '…' never lies over the word that says a chat works; over the time it may", async () => {
    Object.assign(data.hostAgents[0] as object, { status: "working", current_task_id: "t1" });
    wrap();
    await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
    expect(within(row("agent:a1")).getByTestId("chat-row-working")).toBeInTheDocument();
    expect(row("agent:a1").className.split(/\s+/)).toContain("md:group-hover:pr-12");
    expect(row("agent:a2").className.split(/\s+/)).not.toContain("md:group-hover:pr-12");
  });

  it("a viewer who is no admin gets no record menus (the writes are admin-only)", async () => {
    user.current = { id: "u2", role: "operator" };
    wrap();
    await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
    expect(more("chat:c-2")).toBeNull();
    expect(more("agent:a1")).toBeNull();
    expect(more("group:g1")).not.toBeNull();
  });

  it("is reachable by keyboard: arrows move, Enter picks", async () => {
    wrap();
    await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
    more("chat:c-2")!.focus();
    await userEvent.keyboard("{Enter}");
    await waitFor(() => expect(document.activeElement?.getAttribute("data-action")).toBe("rename"));
    await userEvent.keyboard("{ArrowUp}");
    expect(document.activeElement?.getAttribute("data-action")).toBe("delete");
    await userEvent.keyboard("{Enter}");
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("delete asks once, removes the row, and undo restores the chat", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      wrap();
      await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
      fireEvent.click(more("chat:c-2")!);
      fireEvent.click(within(screen.getByRole("menu")).getByText("Delete"));
      const dialog = await screen.findByRole("dialog");
      expect(dialog).toHaveTextContent("Delete chat?");
      expect(dialog).toHaveTextContent("Its history will be removed. You can undo this right after.");
      expect(calls.deleteChat).not.toHaveBeenCalled();
      // The record answers without the chat from now on.
      data.recordChats = data.recordChats.filter((c) => c.id !== "c-2");
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

      await waitFor(() => expect(calls.deleteChat).toHaveBeenCalledWith("c-2"));
      await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(3));
      const toast = await screen.findByTestId("chat-undo-toast");
      expect(toast).toHaveTextContent("Chat deleted");

      data.recordChats = [...data.recordChats, { id: "c-2", title: "Recipe rework", harness: "omp", legacyAgentId: "a1", agentDefault: false, archived: false, pinned: false, lastActivityAt: iso(0, 10), createdAt: iso(0, 9) }];
      fireEvent.click(screen.getByTestId("chat-undo"));
      await waitFor(() => expect(calls.restoreChat).toHaveBeenCalledWith("c-2"));
      await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
      await waitFor(() => expect(screen.queryByTestId("chat-undo-toast")).toBeNull());
    } finally {
      vi.useRealTimers();
    }
  });

  it("cancel in the dialog deletes nothing; the undo goes away by itself", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      wrap();
      await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
      fireEvent.click(more("chat:c-2")!);
      fireEvent.click(within(screen.getByRole("menu")).getByText("Delete"));
      fireEvent.click(within(await screen.findByRole("dialog")).getByText("Cancel"));
      expect(calls.deleteChat).not.toHaveBeenCalled();
      expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4);

      fireEvent.click(more("chat:c-2")!);
      fireEvent.click(within(screen.getByRole("menu")).getByText("Delete"));
      fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
      await screen.findByTestId("chat-undo-toast");
      act(() => {
        vi.advanceTimersByTime(UNDO_MS + 50);
      });
      await waitFor(() => expect(screen.queryByTestId("chat-undo-toast")).toBeNull());
      expect(calls.restoreChat).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("clear history asks once, keeps the row, re-reads the open chat, and undo sets it back", async () => {
    const { QueryClient: QC } = await import("@tanstack/react-query");
    const invalidate = vi.spyOn(QC.prototype, "invalidateQueries");
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      wrap();
      await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
      fireEvent.click(more("agent:a1")!);
      fireEvent.click(within(screen.getByRole("menu")).getByText("Clear history"));
      const dialog = await screen.findByRole("dialog");
      expect(dialog).toHaveTextContent("Clear Recipe rework's history?");
      expect(dialog).toHaveTextContent("The messages disappear from MC. The agent itself keeps its memory.");
      expect(calls.clearChat).not.toHaveBeenCalled();
      fireEvent.click(within(dialog).getByRole("button", { name: "Clear" }));

      await waitFor(() => expect(calls.clearChat).toHaveBeenCalledWith("d-1"));
      expect(calls.deleteChat).not.toHaveBeenCalled();
      const toast = await screen.findByTestId("chat-undo-toast");
      expect(toast).toHaveTextContent("History cleared");
      // The chat stays in the list …
      expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4);
      // … and the agent's own chat view (if open) reads its page again.
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["chat-history", "a1"] });

      fireEvent.click(screen.getByTestId("chat-undo"));
      // The undo names the clear it belongs to, so it cannot undo a later one.
      await waitFor(() => expect(calls.unclearChat).toHaveBeenCalledWith("d-1", null, "2026-11-28T12:00:00+00:00"));
    } finally {
      vi.useRealTimers();
      invalidate.mockRestore();
    }
  });

  it("undo of a clear another device already replaced: no error, the list reads again", async () => {
    calls.unclearChat.mockRejectedValue(new Error('API 409: {"detail":{"reason":"superseded"}}'));
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      wrap();
      await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
      fireEvent.click(more("agent:a1")!);
      fireEvent.click(within(screen.getByRole("menu")).getByText("Clear history"));
      fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Clear" }));
      await screen.findByTestId("chat-undo-toast");
      fireEvent.click(screen.getByTestId("chat-undo"));
      await waitFor(() => expect(calls.unclearChat).toHaveBeenCalled());
      await new Promise((r) => setTimeout(r, 0));
      expect(notify).not.toHaveBeenCalledWith(expect.objectContaining({ type: "error" }));
    } finally {
      vi.useRealTimers();
    }
  });

  it("clear history while the agent works: a calm note, nothing cleared, no undo", async () => {
    calls.clearChat.mockRejectedValue(new Error('API 409: {"detail":{"reason":"busy"}}'));
    wrap();
    await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
    fireEvent.click(more("agent:a1")!);
    fireEvent.click(within(screen.getByRole("menu")).getByText("Clear history"));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(notify).toHaveBeenCalled());
    expect(notify.mock.calls[0][0]).toMatchObject({
      type: "info",
      message: "Recipe rework is working right now – clear it later",
    });
    expect(screen.queryByTestId("chat-undo-toast")).toBeNull();
  });

  it("cancel in the clear dialog clears nothing", async () => {
    wrap();
    await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
    fireEvent.click(more("agent:a1")!);
    fireEvent.click(within(screen.getByRole("menu")).getByText("Clear history"));
    fireEvent.click(within(await screen.findByRole("dialog")).getByText("Cancel"));
    expect(calls.clearChat).not.toHaveBeenCalled();
  });

  it("pin moves the row into Pinned", async () => {
    wrap();
    await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
    expect(screen.queryByTestId("chat-section-pinned")).toBeNull();
    data.recordChats = data.recordChats.map((c) => (c.id === "c-2" ? { ...c, pinned: true } : c));
    await userEvent.click(more("chat:c-2")!);
    await userEvent.click(within(screen.getByRole("menu")).getByText("Pin"));
    expect(calls.updateChat).toHaveBeenCalledWith("c-2", { pinned: true });
    const pinned = await screen.findByTestId("chat-section-pinned");
    expect(within(pinned).getAllByTestId("chat-list-row").map((r) => r.getAttribute("data-chat"))).toEqual(["chat:c-2"]);
  });

  it("phone: a long press opens the sheet and the tap that follows does not open the chat", async () => {
    setPhone(true);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      wrap();
      await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
      const r = row("chat:c-2");
      fireEvent.pointerDown(r, { pointerType: "touch", clientX: 10, clientY: 10 });
      act(() => {
        vi.advanceTimersByTime(600);
      });
      fireEvent.pointerUp(r, { pointerType: "touch" });
      const click = new MouseEvent("click", { bubbles: true, cancelable: true });
      r.dispatchEvent(click);
      expect(click.defaultPrevented).toBe(true);
      expect(await screen.findByTestId("chat-row-sheet")).toBeInTheDocument();
      expect(menuActions()).toEqual(["rename", "pin", "archive", "delete"]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("phone: the lifting finger's click on the backdrop keeps the sheet; a real tap there closes it", async () => {
    setPhone(true);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      wrap();
      await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
      const r = row("chat:c-2");
      fireEvent.pointerDown(r, { pointerType: "touch", clientX: 10, clientY: 10 });
      act(() => {
        vi.advanceTimersByTime(600);
      });
      const sheet = await screen.findByTestId("chat-row-sheet");
      const scrim = within(sheet).getByTestId("chat-row-scrim");
      fireEvent.click(scrim); // ghost click of the lift, no press on the scrim
      // State, not the node (the sheet's exit animation keeps it briefly).
      expect(more("chat:c-2")).toHaveAttribute("aria-expanded", "true");
      fireEvent.pointerDown(scrim);
      fireEvent.click(scrim);
      expect(more("chat:c-2")).toHaveAttribute("aria-expanded", "false");
      await waitFor(() => expect(screen.queryByTestId("chat-row-sheet")).toBeNull());
    } finally {
      vi.useRealTimers();
    }
  });

  it("phone: Android's long-press context menu opens the sheet instead", async () => {
    setPhone(true);
    wrap();
    await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
    const r = row("chat:c-2");
    fireEvent.pointerDown(r, { pointerType: "touch", clientX: 10, clientY: 10 });
    fireEvent.pointerCancel(r, { pointerType: "touch" });
    const ev = new MouseEvent("contextmenu", { bubbles: true, cancelable: true });
    r.dispatchEvent(ev);
    expect(ev.defaultPrevented).toBe(true);
    expect(await screen.findByTestId("chat-row-sheet")).toBeInTheDocument();
  });

  it("desktop: a right click keeps the browser's own menu", async () => {
    wrap();
    await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
    const r = row("chat:c-2");
    fireEvent.pointerDown(r, { pointerType: "mouse", button: 2 });
    const ev = new MouseEvent("contextmenu", { bubbles: true, cancelable: true });
    r.dispatchEvent(ev);
    expect(ev.defaultPrevented).toBe(false);
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("phone: a short tap or a scroll does not open the sheet", async () => {
    setPhone(true);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      wrap();
      await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
      const r = row("chat:c-2");
      fireEvent.pointerDown(r, { pointerType: "touch", clientX: 10, clientY: 10 });
      fireEvent.pointerMove(r, { pointerType: "touch", clientX: 10, clientY: 40 });
      act(() => {
        vi.advanceTimersByTime(600);
      });
      expect(screen.queryByTestId("chat-row-sheet")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("critic findings 28.11.2026", () => {
  it("the main row always shows the agent's name, never a stale record title", async () => {
    // The default chat's title is the agent's name frozen at creation; an
    // agent rename does not touch it.
    data.recordChats = data.recordChats.map((c) => (c.id === "d-1" ? { ...c, title: "Old agent name" } : c));
    wrap();
    await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
    expect(row("agent:a1")).toHaveTextContent("Recipe rework");
    expect(row("agent:a1")).not.toHaveTextContent("Old agent name");
    // …so the main chat offers no rename (it would show nowhere).
    await userEvent.click(more("agent:a1")!);
    expect(menuActions()).toEqual(["pin", "clear"]);
  });

  it("rename of an unnamed further chat starts empty and refuses the bare agent name", async () => {
    wrap();
    await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
    await userEvent.click(more("chat:c-2")!);
    await userEvent.click(within(screen.getByRole("menu")).getByText("Rename"));
    const input = within(await screen.findByRole("dialog")).getByRole("textbox") as HTMLInputElement;
    expect(input.value).toBe("");
    expect(input.placeholder).toBe("Recipe rework · chat 2");
    await userEvent.type(input, "Recipe rework{Enter}");
    expect(calls.updateChat).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog")).toHaveTextContent("Pick a name other than the agent's");
  });

});

// Operator finding 25.12.2026 (installed app, iPhone): the old centred window
// sat under the keyboard, showed two headings ("Rename" / "Rename chat") and
// iOS offered to fill in a contact because the field looked like a person's name.
describe("rename window", () => {
  async function openRename(key: string) {
    await waitFor(() => expect(more(key)).toBeTruthy());
    await userEvent.click(more(key)!);
    await userEvent.click(within(screen.getByRole("menu")).getByText("Rename"));
    const dialog = await screen.findByRole("dialog", { name: "Rename chat" });
    return { dialog, field: within(dialog).getByRole("textbox") as HTMLInputElement };
  }

  beforeEach(() => {
    data.recordChats = data.recordChats.map((c) => (c.id === "c-2" ? { ...c, title: "Release notes" } : c));
  });

  it("one title, the current name selected, and nothing that looks like a person's name to the browser", async () => {
    wrap();
    const { dialog, field } = await openRename("chat:c-2");
    expect(dialog).toHaveClass("ui-scope");
    expect(within(dialog).queryByText("Rename")).toBeNull();
    expect(within(dialog).getAllByText("Rename chat")).toHaveLength(1);
    expect(field.value).toBe("Release notes");
    await waitFor(() => expect(field).toHaveFocus());
    expect([field.selectionStart, field.selectionEnd]).toEqual([0, "Release notes".length]);
    expect(field).toHaveAttribute("autocomplete", "off");
    const said = [field.name, field.id, field.getAttribute("aria-label") ?? "", ...Array.from(field.labels ?? []).map((l) => l.textContent ?? "")].join(" ");
    expect(said).not.toMatch(/name|title/i);
  });

  it("Enter saves the new name", async () => {
    wrap();
    const { field } = await openRename("chat:c-2");
    await userEvent.clear(field);
    await userEvent.type(field, "Release plan{Enter}");
    await waitFor(() => expect(calls.updateChat).toHaveBeenCalledWith("c-2", { title: "Release plan" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("Cancel closes without saving", async () => {
    wrap();
    const { dialog } = await openRename("chat:c-2");
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(calls.updateChat).not.toHaveBeenCalled();
  });

  it("phone: a sheet from the bottom, not the centred window", async () => {
    setPhone(true);
    wrap();
    const { dialog, field } = await openRename("chat:c-2");
    expect(dialog.className).toContain("rounded-t-2xl");
    expect(field.value).toBe("Release notes");
  });
});

describe("critic findings 28.11.2026, continued", () => {
  it("deleting the open chat of the core goes to the chat list, not into an older chat of its agent", async () => {
    const { setOpenChat } = await import("../useChatList");
    nav.pathname = "/chat";
    act(() => setOpenChat("c-2"));
    try {
      data.coreOn = true;
      data.recordChats = data.recordChats.map((c) => ({ ...c, core: true }));
      wrap();
      await waitFor(() => expect(more("chat:c-2")).toBeTruthy());
      fireEvent.click(more("chat:c-2")!);
      fireEvent.click(within(screen.getByRole("menu")).getByText("Delete"));
      fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
      await waitFor(() => expect(calls.deleteChat).toHaveBeenCalledWith("c-2"));
      expect(nav.replace).toHaveBeenLastCalledWith("/chats");
    } finally {
      act(() => setOpenChat(null));
      nav.pathname = "/models";
    }
  });

  it("undo after deleting the open chat brings the operator back into it", async () => {
    const { setOpenChat } = await import("../useChatList");
    nav.pathname = "/sessions";
    act(() => setOpenChat("c-2"));
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      wrap();
      await waitFor(() => expect(screen.getAllByTestId("chat-list-row")).toHaveLength(4));
      fireEvent.click(more("chat:c-2")!);
      fireEvent.click(within(screen.getByRole("menu")).getByText("Delete"));
      fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
      await waitFor(() => expect(calls.deleteChat).toHaveBeenCalledWith("c-2"));
      // Left for the agent's own chat at once…
      expect(nav.replace).toHaveBeenLastCalledWith(expect.not.stringContaining("chat=c-2"));
      await screen.findByTestId("chat-undo-toast");
      fireEvent.click(screen.getByTestId("chat-undo"));
      await waitFor(() => expect(calls.restoreChat).toHaveBeenCalledWith("c-2"));
      // …and back into the restored chat on undo.
      await waitFor(() => expect(nav.replace).toHaveBeenLastCalledWith(expect.stringContaining("chat=c-2")));
    } finally {
      vi.useRealTimers();
      act(() => setOpenChat(null));
      nav.pathname = "/models";
    }
  });
});
