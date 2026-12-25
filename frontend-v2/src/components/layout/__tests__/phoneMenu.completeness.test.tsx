/**
 * Completeness guard for the phone navigation.
 *
 * Phone shell since 04.12.2026 (operator decision): no bottom dock. The chat
 * drawer behind the sidebar icon is the one menu — Chat · Models · Knowledge ·
 * More (the same rows as the desktop column) plus Settings, then the chats.
 * Memory and Skills sit on the Knowledge landing, every other page on the
 * More page (/more). Everything the earlier menus offered must still be
 * reachable on the phone without typing a URL — through the app bar, the
 * drawer, the Knowledge landing or More (account, board, log out and theme
 * stay in Settings).
 *
 * The expected set is built from the whole `nav.page` registry (ADR-107)
 * plus CHROME_ITEMS, not from the menus' own placement logic, so dropping a
 * destination anywhere turns this red. A page registered in the test shows up
 * as a main row or on More by itself (sabotage probe: render a fixed list in
 * MainNavRows or MorePagesSection → red).
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within, cleanup } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

vi.hoisted(() => {
  const store: Record<string, string> = {};
  Object.defineProperty(globalThis, "localStorage", {
    value: {
      getItem: (k: string) => store[k] ?? null,
      setItem: (k: string, v: string) => { store[k] = v; },
      removeItem: (k: string) => { delete store[k]; },
      clear: () => { for (const k of Object.keys(store)) delete store[k]; },
    },
    configurable: true,
    writable: true,
  });
});

const router = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn(), refresh: vi.fn() }));
vi.mock("next/navigation", () => ({
  useRouter: () => router,
  usePathname: () => "/agents",
  useSearchParams: () => new URLSearchParams(),
}));

const api = vi.hoisted(() => ({
  /** The user's stored `nav.layout`; null = nothing stored (404). */
  navLayout: null as unknown,
  signOut: vi.fn(),
  boards: [
    { id: "b1", name: "Board One", color: null, icon: null },
    { id: "b2", name: "Board Two", color: null, icon: null },
  ],
}));
vi.mock("@/lib/api", () => ({
  signOut: api.signOut,
  api: {
    approvals: { list: vi.fn(async () => []) },
    boards: { list: vi.fn(async () => api.boards) },
    tasks: { list: vi.fn(async () => []), comments: { list: vi.fn(async () => []) } },
    agents: {
      list: vi.fn(async () => []),
      listDockerSessions: vi.fn(async () => []),
      listHostSessions: vi.fn(async () => [{ id: "a1", name: "Lead" }]),
    },
    groups: { list: vi.fn(async () => []) },
    system: { status: vi.fn(async () => ({ components: { database: { status: "ok" }, redis: { status: "ok" } } })) },
    schedule: { listJobs: vi.fn(async () => []) },
    runtimes: { liveStatus: vi.fn(async () => ({ live: {}, watcher_enabled: true, interval: 30 })) },
    heads: { list: vi.fn(async () => ({ runs: [] })), pairs: vi.fn(async () => null) },
    vault: { list: vi.fn(async () => ({ count: 0, items: [] })) },
    skills: { list: vi.fn(async () => ({ skills: [], total: 0 })) },
    settings: {
      get: vi.fn(async () => {
        if (api.navLayout === null) throw new Error("API 404: Setting not found");
        return { key: "nav.layout", value: api.navLayout };
      }),
      set: vi.fn(async (key: string, value: unknown) => ({ key, value })),
    },
  },
}));
vi.mock("@/components/layout/AppShell", () => ({
  default: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));

const store = vi.hoisted(() => ({
  activeBoardId: "b1",
  currentUser: { id: "u1", name: "Operator", email: "op@example.test", role: "admin" },
  setActiveBoardId: vi.fn(),
}));
vi.mock("@/lib/store", () => ({
  useAppStore: Object.assign((sel?: (s: typeof store) => unknown) => (sel ? sel(store) : store), {
    setState: () => {},
  }),
}));

const voice = vi.hoisted(() => ({ toggleButton: vi.fn() }));
// What waits on the operator (inbox "For you" + red journeys). The badge used
// to sit on the dock's Chat tab; now it rides the drawer's Chat row and the
// drawer button.
const waiting = vi.hoisted(() => ({ count: 0 }));
vi.mock("@/hooks/useWaitingCount", () => ({ useWaitingCount: () => waiting.count }));
vi.mock("@/components/voice/VoiceWidget", () => ({
  VoiceButton: () => <button type="button" data-testid="appbar-voice">voice</button>,
  useVoiceContext: () => voice,
}));
vi.mock("@/components/shared/CreateTaskModal", () => ({
  CreateTaskModal: ({ openRequest }: { openRequest?: number }) =>
    openRequest ? <div data-testid="create-task-modal" /> : null,
}));

import { CHROME_ITEMS } from "@/lib/nav";
import { navPages } from "@/extensionPoints/navPages";
import { Rocket } from "lucide-react";
import MobileNav, { MobileNavProvider } from "../MobileNav";
import { ChatDrawer } from "../ChatDrawer";
import { MorePagesSection } from "@/components/settings/MorePagesSection";
import KnowledgePage from "@/app/knowledge/page";
import ChatsPage from "@/app/chats/page";
import { PhoneAccountPanel } from "@/components/settings/PhoneAccountPanel";
import { AppearanceSection } from "@/components/settings/AppearanceSection";

function wrap(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

function renderPhoneChrome() {
  return wrap(
    <MobileNavProvider>
      <MobileNav />
      <ChatDrawer />
    </MobileNavProvider>,
  );
}

const pathOf = (href: string | null) => (href ?? "").split("?")[0];
const linksIn = (el: HTMLElement) =>
  [...el.querySelectorAll("a[href]")].map((a) => pathOf(a.getAttribute("href")));

/** Every page with a menu entry (the whole `nav.page` registry) + the chrome row (Settings). */
const OLD_DRAWER_ROUTES = [...navPages.all().map((p) => p.href), ...CHROME_ITEMS];

/** Every route reachable on the phone without a URL: app bar + drawer + Knowledge + More. */
async function reachablePhoneRoutes(): Promise<Set<string>> {
  renderPhoneChrome();
  const found = new Set<string>();
  linksIn(document.body).forEach((h) => found.add(h));
  await userEvent.click(screen.getByTestId("drawer-button"));
  linksIn(screen.getByTestId("chat-drawer")).forEach((h) => found.add(h));
  cleanup();
  // The chats list is a page of its own since 24.12.2026 (the sheet's "Chats").
  wrap(
    <MobileNavProvider>
      <ChatsPage />
    </MobileNavProvider>,
  );
  await waitFor(() => expect(screen.getAllByTestId("chat-list-row").length).toBeGreaterThan(0));
  linksIn(screen.getByTestId("chats-page")).forEach((h) => found.add(h));
  cleanup();
  wrap(<MorePagesSection />);
  linksIn(screen.getByTestId("more-pages")).forEach((h) => found.add(h));
  cleanup();
  wrap(<KnowledgePage />);
  linksIn(screen.getByTestId("knowledge-links")).forEach((h) => found.add(h));
  return found;
}

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "a1" }]));
  router.replace.mockClear();
  api.signOut.mockClear();
  store.setActiveBoardId.mockClear();
  voice.toggleButton.mockClear();
  waiting.count = 0;
  api.navLayout = null;
});

describe("phone navigation completeness (app bar + drawer + Knowledge + More)", () => {
  it("the navigation tree is not empty (guards the guard)", () => {
    expect(OLD_DRAWER_ROUTES.length).toBeGreaterThanOrEqual(15);
  });

  it("every route of the navigation tree is reachable via app bar, drawer, Knowledge or More", async () => {
    const found = await reachablePhoneRoutes();
    const missing = OLD_DRAWER_ROUTES.filter((h) => !found.has(h));
    expect(missing).toEqual([]);
  });

  it("a page registered for main is a drawer row, one registered for More is on More", async () => {
    const offMain = navPages.register({
      id: "test-main",
      buildingBlock: "core",
      label: { key: "test.main", fallback: "Probe main" },
      icon: Rocket,
      href: "/test-main",
      defaultPlacement: "main",
    });
    const offMore = navPages.register({
      id: "test-more",
      buildingBlock: "core",
      label: { key: "test.more", fallback: "Probe more" },
      icon: Rocket,
      href: "/test-more",
      defaultPlacement: "more",
    });
    try {
      renderPhoneChrome();
      await userEvent.click(screen.getByTestId("drawer-button"));
      const drawer = screen.getByTestId("chat-drawer");
      expect(drawer.querySelector('a[data-tab="test-main"]')).toHaveAttribute("href", "/test-main");
      expect(within(drawer).getByText("Probe main")).toBeInTheDocument();
      cleanup();
      wrap(<MorePagesSection />);
      expect(within(screen.getByTestId("more-pages")).getByRole("link", { name: /Probe more/ })).toHaveAttribute(
        "href",
        "/test-more",
      );
    } finally {
      offMain();
      offMore();
    }
  });

  // ADR-107 §5 (PR C2): a page the user switched off is in no menu (the
  // search still finds it: CommandPalette.test.tsx). Sabotage probe: let
  // MorePagesSection or MainNavRows ignore the stored layout → red.
  it("a page placed 'off' is in no menu; the stored order is the drawer's order", async () => {
    api.navLayout = { v: 1, main: ["chat", "agents", "models", "knowledge"], more: [], off: ["insights"] };
    const found = await reachablePhoneRoutes();
    expect(found.has("/insights")).toBe(false);
    expect(found.has("/agents")).toBe(true);
    cleanup();
    renderPhoneChrome();
    await userEvent.click(screen.getByTestId("drawer-button"));
    const drawer = screen.getByTestId("chat-drawer");
    await waitFor(() =>
      expect([...within(drawer).getByTestId("nav-sheet-main").querySelectorAll("a[data-tab]")].map((a) => a.getAttribute("data-tab"))).toEqual([
        "chat", "agents", "models", "knowledge",
      ]),
    );
    expect(drawer.querySelector('a[data-tab="insights"]')).toBeNull();
  });

  // D20: data and page cannot drift — the pages that say "I am linked on the
  // Knowledge landing" are exactly the links that landing renders.
  it("the nav.page entries with landing 'knowledge' are the Knowledge page's links", () => {
    wrap(<KnowledgePage />);
    const rendered = linksIn(screen.getByTestId("knowledge-links")).sort();
    const declared = navPages.all().filter((p) => p.landing === "knowledge").map((p) => p.href).sort();
    expect(declared).toEqual(rendered);
  });

  it("with nothing left for More, the drawer draws no More row", async () => {
    const main = ["chat", "models", "knowledge", "inbox"];
    api.navLayout = {
      v: 1,
      main,
      more: ["memory", "skills"],
      off: navPages.all().map((p) => p.id).filter((id) => !main.includes(id) && id !== "memory" && id !== "skills"),
    };
    renderPhoneChrome();
    await userEvent.click(screen.getByTestId("drawer-button"));
    const drawer = screen.getByTestId("chat-drawer");
    await waitFor(() => expect(drawer.querySelector('a[data-tab="inbox"]')).not.toBeNull());
    expect(drawer.querySelector('a[data-tab="more"]')).toBeNull();
  });

  it("the phone chrome has no bottom dock", () => {
    renderPhoneChrome();
    expect(screen.queryByTestId("mobile-tab-bar")).toBeNull();
    // Before the drawer opens, no Chat · Models · Knowledge row is on screen.
    expect(document.querySelector("[data-tab]")).toBeNull();
  });

  it("the sheet offers Chats (→ the chats list), Models, Knowledge, Settings and More (→ every other page)", async () => {
    renderPhoneChrome();
    await userEvent.click(screen.getByTestId("drawer-button"));
    const drawer = screen.getByTestId("chat-drawer");
    const row = (tab: string) => drawer.querySelector(`a[data-tab="${tab}"]`);
    expect(row("chat")).toHaveAttribute("href", "/chats");
    expect(row("chat")).toHaveTextContent("Chats");
    expect(row("models")).toHaveAttribute("href", "/runtimes");
    expect(row("knowledge")).toHaveAttribute("href", "/knowledge");
    expect(row("more")).toHaveAttribute("href", "/more");
    expect(row("agents")).toHaveAttribute("href", "/agents");
    expect(row("inbox")).toBeNull(); // behind More
    expect(within(drawer).getByRole("link", { name: "Settings" })).toHaveAttribute("href", "/settings");
  });

  it("the inbox's number stands on More (Inbox is behind it), never on Chats", async () => {
    // Lead picture 24.12.2026: Chats said "2" over a list with one quiet chat.
    waiting.count = 3;
    renderPhoneChrome();
    await userEvent.click(screen.getByTestId("drawer-button"));
    const drawer = screen.getByTestId("chat-drawer");
    const chatRow = drawer.querySelector('a[data-tab="chat"]') as HTMLElement;
    expect(within(chatRow).queryByTestId("main-nav-badge")).toBeNull();
    const moreRow = drawer.querySelector('a[data-tab="more"]') as HTMLElement;
    expect(within(moreRow).getByTestId("main-nav-badge")).toHaveTextContent("3");
    expect(within(moreRow).getByLabelText("3 waiting for you")).toBeInTheDocument();
  });

  it("the drawer button carries a dot while something waits — none when nothing does", () => {
    waiting.count = 2;
    renderPhoneChrome();
    const button = screen.getByTestId("drawer-button");
    expect(within(button).getByTestId("drawer-button-dot")).toBeInTheDocument();
    // "waiting for you" is the one place amber speaks; never the bone accent
    expect(within(button).getByTestId("drawer-button-dot").getAttribute("style")).toContain("--color-status-warning");
    expect(button).toHaveAccessibleName("Open menu, 2 waiting for you");
    cleanup();
    waiting.count = 0;
    renderPhoneChrome();
    expect(screen.queryByTestId("drawer-button-dot")).toBeNull();
    expect(screen.getByTestId("drawer-button")).toHaveAccessibleName("Open menu");
  });

  it("the chats list page has every chat one tap away, and New chat leads to the picker", async () => {
    wrap(
      <MobileNavProvider>
        <ChatsPage />
      </MobileNavProvider>,
    );
    const drawer = screen.getByTestId("chats-page");
    await waitFor(() =>
      expect(within(drawer).getByText("Lead").closest("a")).toHaveAttribute("href", "/sessions?agent=a1&enter=1"),
    );
    expect(within(drawer).getByRole("link", { name: "New chat" })).toHaveAttribute("href", "/sessions?new=1");
  });

  it("six pinned pages stand at the thumb in the stored order; the ranked rest above, every other page behind More", async () => {
    const main = ["chat", "inbox", "agents", "models", "knowledge", "insights"];
    api.navLayout = { v: 1, main, more: ["memory", "skills"], off: [] };
    renderPhoneChrome();
    await userEvent.click(screen.getByTestId("drawer-button"));
    const bottom = within(screen.getByTestId("chat-drawer")).getByTestId("nav-sheet-main");
    await waitFor(() =>
      expect([...bottom.querySelectorAll("a[data-tab]")].map((a) => a.getAttribute("data-tab"))).toEqual(main),
    );
    expect(screen.getByTestId("chat-drawer").querySelector('a[data-tab="more"]')).toHaveAttribute("href", "/more");
  });

  // K3 (nothing cut off): the drawer tiles are ~77 px wide at 390 px with
  // 11 px labels; the longest menu name today, "Leistungstest" (de, 13
  // characters), measures ~70 px in the browser. jsdom cannot measure text,
  // so this guards the character budget for every page and both languages —
  // a longer name needs a new look at the tiles (picture at 390 px), not a "…".
  it("every menu name fits a drawer tile (≤ 13 characters) in English and German", () => {
    const TILE_LABEL_MAX = 13;
    const read = (lang: string) =>
      JSON.parse(readFileSync(resolve(__dirname, `../../../../messages/${lang}.json`), "utf8")) as Record<string, unknown>;
    const lookup = (msgs: Record<string, unknown>, key: string, fallback: string) => {
      const v = key.split(".").reduce<unknown>((o, k) => (o && typeof o === "object" ? (o as Record<string, unknown>)[k] : undefined), msgs);
      return typeof v === "string" ? v : fallback;
    };
    const tooLong: string[] = [];
    for (const lang of ["en", "de"]) {
      const msgs = read(lang);
      const names = navPages.all().map((p) => {
        const l = p.menu?.label ?? p.label;
        return lookup(msgs, l.key, l.fallback);
      });
      names.push(lookup(msgs, "cockpit.more", "More"));
      for (const n of names) if (n.length > TILE_LABEL_MAX) tooLong.push(`${lang}: ${n} (${n.length})`);
    }
    expect(tooLong).toEqual([]);
  });

  it("the drawer's Jarvis button starts Jarvis (the voice assistant), not the lead agent's call", async () => {
    renderPhoneChrome();
    await userEvent.click(screen.getByTestId("drawer-button"));
    await userEvent.click(within(screen.getByTestId("chat-drawer")).getByRole("button", { name: "Talk to Jarvis" }));
    expect(voice.toggleButton).toHaveBeenCalledTimes(1);
  });

  it("the head names the page from the menu register, with the menu button and no old wordmark bar", () => {
    renderPhoneChrome();
    expect(screen.getByTestId("mobile-app-bar-title")).toBeInTheDocument();
    expect(screen.getByTestId("drawer-button")).toBeInTheDocument();
    expect(screen.queryByTestId("appbar-voice")).toBeNull();
  });

  it("the Settings page carries the phone account panel (board, account, log out)", () => {
    // Rendering the whole 2 400-line Settings page here would test far more
    // than this guard needs; the panel's behaviour is tested below.
    const page = readFileSync(resolve(__dirname, "../../../app/settings/page.tsx"), "utf8");
    expect(page).toMatch(/<PhoneAccountPanel\s*\/>/);
  });

  it("Settings (reached from the sheet) shows who is signed in", async () => {
    wrap(<PhoneAccountPanel />);
    const user = screen.getByTestId("phone-account-user");
    expect(user).toHaveTextContent("Operator");
    expect(user).toHaveTextContent("op@example.test");
  });

  it("Settings switches the board", async () => {
    wrap(<PhoneAccountPanel />);
    await userEvent.click(await screen.findByTestId("phone-board-toggle"));
    await userEvent.click(screen.getByRole("radio", { name: /Board Two/ }));
    expect(store.setActiveBoardId).toHaveBeenCalledWith("b2");
  });

  it("Settings logs out", async () => {
    wrap(<PhoneAccountPanel />);
    await userEvent.click(screen.getByTestId("phone-logout"));
    expect(api.signOut).toHaveBeenCalledTimes(1);
    expect(router.replace).toHaveBeenCalledWith("/login");
  });

  it("the theme switch lives in Settings › Appearance — and not in the drawer", async () => {
    wrap(<AppearanceSection />);
    expect(screen.getByRole("radiogroup")).toBeInTheDocument();
    cleanup();
    renderPhoneChrome();
    await userEvent.click(screen.getByTestId("drawer-button"));
    expect(within(screen.getByTestId("chat-drawer")).queryByRole("radiogroup")).toBeNull();
  });
});
