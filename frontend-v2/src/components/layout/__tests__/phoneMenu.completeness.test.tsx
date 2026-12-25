/**
 * Completeness guard for the phone navigation.
 *
 * Phone shell since 25.12.2026 (operator picture `eine-uebersicht/2.png`):
 * one overview (`/chats`) — above the chats the ways (the main pages after
 * Chat as rows, then More, which unfolds every remaining page in place), at
 * the bottom Talk to Jarvis and Settings. Every other page's head carries a
 * back arrow to the overview, no menu. Memory and Skills sit on the
 * Knowledge landing. Everything the earlier menus offered must still be
 * reachable on the phone without typing a URL — through the overview, the
 * Knowledge landing or the More page (account, board, log out and theme stay
 * in Settings).
 *
 * The expected set is built from the whole `nav.page` registry (ADR-107)
 * plus CHROME_ITEMS, not from the menus' own placement logic, so dropping a
 * destination anywhere turns this red. A page registered in the test shows up
 * in the ways, the unfolded More or on the More page by itself (sabotage
 * probe: render a fixed list in MainNavRows or MorePagesSection → red).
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

const router = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn(), refresh: vi.fn(), back: vi.fn() }));
const nav = vi.hoisted(() => ({ path: "/chats" }));
vi.mock("next/navigation", () => ({
  useRouter: () => router,
  usePathname: () => nav.path,
  useSearchParams: () => new URLSearchParams(),
}));

const api = vi.hoisted(() => ({
  /** The user's stored `nav.layout`; null = nothing stored (404). */
  navLayout: null as unknown,
  /** What the runtime watcher last saw served. */
  live: {} as Record<string, { reachable: boolean; served_model: string | null }>,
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
    runtimes: { liveStatus: vi.fn(async () => ({ live: api.live, watcher_enabled: true, interval: 30 })) },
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
// What waits on the operator in the inbox ("For you" + red journeys): its
// number stands on Inbox, or on More behind which Inbox is.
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
import { MorePagesSection } from "@/components/settings/MorePagesSection";
import KnowledgePage from "@/app/knowledge/page";
import ChatsPage from "@/app/chats/page";
import { PhoneAccountPanel } from "@/components/settings/PhoneAccountPanel";
import { AppearanceSection } from "@/components/settings/AppearanceSection";

function wrap(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

/** The overview (`/chats`) as the phone shows it: head, ways, chats, jobs, floor. */
function renderOverview() {
  nav.path = "/chats";
  return wrap(
    <MobileNavProvider>
      <ChatsPage />
    </MobileNavProvider>,
  );
}

/** Any other page's head on the phone. */
function renderPageHead(path = "/agents") {
  nav.path = path;
  return wrap(
    <MobileNavProvider>
      <MobileNav />
    </MobileNavProvider>,
  );
}

/** The overview with its More unfolded. */
async function openMore() {
  renderOverview();
  await userEvent.click(screen.getByTestId("overview-more"));
  return screen.getByTestId("overview-more-list");
}

const pathOf = (href: string | null) => (href ?? "").split("?")[0];
const linksIn = (el: HTMLElement) =>
  [...el.querySelectorAll("a[href]")].map((a) => pathOf(a.getAttribute("href")));
const tabsIn = (el: HTMLElement) => [...el.querySelectorAll("[data-tab]")].map((a) => a.getAttribute("data-tab"));

/** Pages deliberately in no menu, with the reason. Each is still a registered
 *  page: Cmd-K and its address reach it, Settings › Navigation can place it. */
const NOT_IN_MENU: Record<string, string> = {
  // Operator decision 25.12.2026: a tool for measuring runtimes, not a daily
  // way; a runtime's bench card on Models links to it.
  "/bench": "Benchmark",
};

/** Every page with a menu entry (the whole `nav.page` registry, minus the
 *  pages deliberately in no menu) + the chrome row (Settings). */
const OLD_DRAWER_ROUTES = [...navPages.all().map((p) => p.href).filter((h) => !(h in NOT_IN_MENU)), ...CHROME_ITEMS];

/** Every route reachable on the phone without a URL: the overview (ways,
 *  unfolded More, chats, floor), Knowledge and the More page. */
async function reachablePhoneRoutes(): Promise<Set<string>> {
  const found = new Set<string>();
  const list = await openMore();
  linksIn(document.body).forEach((h) => found.add(h));
  linksIn(list).forEach((h) => found.add(h));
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
  api.live = {};
});

describe("phone navigation completeness (the overview, Knowledge and More)", () => {
  it("the navigation tree is not empty (guards the guard)", () => {
    expect(OLD_DRAWER_ROUTES.length).toBeGreaterThanOrEqual(15);
  });

  it("every route of the navigation tree is reachable from the overview, Knowledge or More", async () => {
    const found = await reachablePhoneRoutes();
    const missing = OLD_DRAWER_ROUTES.filter((h) => !found.has(h));
    expect(missing).toEqual([]);
  });

  it("a page deliberately in no menu is on no menu surface, yet stays registered (Cmd-K, its address)", async () => {
    for (const href of Object.keys(NOT_IN_MENU)) {
      const page = navPages.all().find((p) => p.href === href);
      expect(page, `${href} is still a registered page`).toBeDefined();
      expect(page?.defaultPlacement).toBe("off");
    }
    const found = await reachablePhoneRoutes();
    for (const href of Object.keys(NOT_IN_MENU)) expect(found.has(href), href).toBe(false);
  });

  it("a page registered for main is a way on the overview, one registered for More unfolds under More and is on the More page", async () => {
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
      const list = await openMore();
      const ways = screen.getByTestId("overview-ways");
      expect(within(ways).getByText("Probe main").closest("a")).toHaveAttribute("href", "/test-main");
      expect(list.querySelector('a[data-tab="test-more"]')).toHaveAttribute("href", "/test-more");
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
  it("a page placed 'off' is in no menu; the stored order is the order of the ways", async () => {
    api.navLayout = { v: 1, main: ["chat", "agents", "models", "knowledge"], more: [], off: ["insights"] };
    const found = await reachablePhoneRoutes();
    expect(found.has("/insights")).toBe(false);
    expect(found.has("/agents")).toBe(true);
    cleanup();
    renderOverview();
    await waitFor(() => expect(tabsIn(screen.getByTestId("overview-ways"))).toEqual(["agents", "models", "knowledge", "more"]));
    await userEvent.click(screen.getByTestId("overview-more"));
    expect(tabsIn(screen.getByTestId("overview-more-list")).length).toBeGreaterThan(0);
    expect(document.querySelector('[data-tab="insights"]')).toBeNull();
  });

  // D20: data and page cannot drift — the pages that say "I am linked on the
  // Knowledge landing" are exactly the links that landing renders.
  it("the nav.page entries with landing 'knowledge' are the Knowledge page's links", () => {
    wrap(<KnowledgePage />);
    const rendered = linksIn(screen.getByTestId("knowledge-links")).sort();
    const declared = navPages.all().filter((p) => p.landing === "knowledge").map((p) => p.href).sort();
    expect(declared).toEqual(rendered);
  });

  it("More unfolds every page of More in place — no row to the More page — and folds again", async () => {
    const list = await openMore();
    const more = screen.getByTestId("overview-more");
    expect(more).toHaveAttribute("aria-expanded", "true");
    expect(list.querySelector('a[data-tab="inbox"]')).toHaveAttribute("href", "/inbox");
    expect(list.querySelector('a[href="/more"]')).toBeNull();
    await userEvent.click(more);
    expect(more).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("overview-more-list")).toBeNull();
  });

  it("no page but the overview carries the ways and the floor, and no page carries a menu", () => {
    renderPageHead("/agents");
    expect(screen.queryByTestId("overview-ways")).toBeNull();
    expect(screen.queryByTestId("overview-foot")).toBeNull();
    expect(screen.queryByTestId("drawer-button")).toBeNull();
    expect(document.querySelector("[data-tab]")).toBeNull();
  });

  it("the overview's ways are Models and Knowledge, its More the ranked pages first, Settings stands in the floor", async () => {
    const list = await openMore();
    const ways = screen.getByTestId("overview-ways");
    expect(ways.querySelector('a[data-tab="models"]')).toHaveAttribute("href", "/runtimes");
    expect(ways.querySelector('a[data-tab="knowledge"]')).toHaveAttribute("href", "/knowledge");
    expect(ways.querySelector('[data-tab="chat"]')).toBeNull();
    const ranked = navPages.all().filter((p) => p.sheetRank !== undefined && p.defaultPlacement === "more");
    expect(tabsIn(list).slice(0, ranked.length).sort()).toEqual(ranked.map((p) => p.id).sort());
    expect(within(screen.getByTestId("overview-foot")).getByRole("link", { name: "Settings" })).toHaveAttribute("href", "/settings");
  });

  it("the inbox's number stands on More (Inbox is behind it), never on the chats", async () => {
    // Lead picture 24.12.2026: Chats said "2" over a list with one quiet chat.
    waiting.count = 3;
    renderOverview();
    const more = screen.getByTestId("overview-more");
    // Folded: More carries what waits behind it.
    await waitFor(() => expect(within(more).getByLabelText("3 waiting for you")).toHaveTextContent("3"));
    await userEvent.click(more);
    // Unfolded: Inbox carries its own number, More no longer repeats it (K3).
    const inbox = screen.getByTestId("overview-more-list").querySelector('a[data-tab="inbox"]') as HTMLElement;
    expect(within(inbox).getByLabelText("3 waiting for you")).toHaveTextContent("3");
    expect(within(more).queryByLabelText("3 waiting for you")).toBeNull();
    expect(within(screen.getByTestId("chats-head")).queryByText("3")).toBeNull();
  });

  it("the chats list page has every chat one tap away, and New chat leads to the picker", async () => {
    renderOverview();
    const page = screen.getByTestId("chats-page");
    await waitFor(() =>
      expect(within(page).getByText("Lead").closest("a")).toHaveAttribute("href", "/sessions?agent=a1&enter=1"),
    );
    expect(within(page).getByRole("link", { name: "New chat" })).toHaveAttribute("href", "/sessions?new=1");
  });

  it("the overview's head is the brand's name, without a back arrow", () => {
    renderOverview();
    expect(within(screen.getByTestId("chats-head")).getByRole("heading")).toHaveTextContent(/\S/);
    expect(within(screen.getByTestId("chats-head")).queryByTestId("back-to-overview")).toBeNull();
  });

  it("six pinned pages: every one after Chat is a way in the stored order, More unfolds the rest", async () => {
    const main = ["chat", "inbox", "agents", "models", "knowledge", "insights"];
    api.navLayout = { v: 1, main, more: ["memory", "skills"], off: [] };
    renderOverview();
    const ways = screen.getByTestId("overview-ways");
    await waitFor(() => expect(tabsIn(ways).slice(0, 5)).toEqual(["inbox", "agents", "models", "knowledge", "insights"]));
    await userEvent.click(screen.getByTestId("overview-more"));
    // Skills is ranked for the fold; Memory sits on the Knowledge landing; no way twice.
    const fold = tabsIn(screen.getByTestId("overview-more-list"));
    expect(fold).toContain("skills");
    expect(fold).not.toContain("memory");
    for (const id of main) expect(fold).not.toContain(id);
  });

  // K3 (nothing cut off): an overview row at 360 px leaves ~200 px for its
  // name beside the icon and a number ("1 running") at 15 px — about 22
  // characters. jsdom cannot measure text, so this guards the character
  // budget for every page and both languages — a longer name needs a new
  // look at the row (picture at 360 px), not a "…".
  it("every name on the overview fits its row (≤ 22 characters) in English and German", () => {
    const ROW_LABEL_MAX = 22;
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
      names.push(lookup(msgs, "cockpit.more", "?"), lookup(msgs, "cockpit.talkToJarvis", "?"), lookup(msgs, "cockpit.settings", "?"));
      for (const n of names) if (n.length > ROW_LABEL_MAX || n === "?") tooLong.push(`${lang}: ${n} (${n.length})`);
    }
    expect(tooLong).toEqual([]);
  });

  it("Talk to Jarvis in the floor starts Jarvis (the voice assistant), not the lead agent's call", async () => {
    renderOverview();
    await userEvent.click(within(screen.getByTestId("overview-foot")).getByRole("button", { name: "Talk to Jarvis" }));
    expect(voice.toggleButton).toHaveBeenCalledTimes(1);
  });

  it("a page's head names the page from the menu register, with the back arrow and no old wordmark bar", () => {
    renderPageHead("/agents");
    expect(screen.getByTestId("mobile-app-bar-title")).toHaveTextContent("Agents");
    expect(screen.getByTestId("back-to-overview")).toHaveAccessibleName("Back to overview");
    expect(screen.queryByTestId("appbar-voice")).toBeNull();
  });

  it("the Settings page carries the phone account panel (board, account, log out)", () => {
    // Rendering the whole 2 400-line Settings page here would test far more
    // than this guard needs; the panel's behaviour is tested below.
    const page = readFileSync(resolve(__dirname, "../../../app/settings/page.tsx"), "utf8");
    expect(page).toMatch(/<PhoneAccountPanel\s*\/>/);
  });

  it("Settings (reached from the overview's floor) shows who is signed in", async () => {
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

  it("the theme switch lives in Settings › Appearance — and not in the overview's More", async () => {
    wrap(<AppearanceSection />);
    expect(screen.getByRole("radiogroup")).toBeInTheDocument();
    cleanup();
    const list = await openMore();
    expect(within(list).queryByRole("radiogroup")).toBeNull();
  });
});

// The layout of the picture (`eine-uebersicht/2.png`), top to bottom.
describe("the overview's layout", () => {
  it("one scroll area holds the ways, the line and the chats; the floor stays outside it; no tab bar", async () => {
    renderOverview();
    const scroll = screen.getByTestId("chats-scroll");
    const ways = screen.getByTestId("overview-ways");
    const line = screen.getByTestId("overview-line");
    const list = await screen.findByTestId("chat-list");
    expect(scroll).toContainElement(ways);
    expect(scroll).toContainElement(list);
    // Order: ways, then the line, then the chats.
    expect(ways.compareDocumentPosition(line) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(line.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const foot = screen.getByTestId("overview-foot");
    expect(scroll).not.toContainElement(foot);
    expect(scroll.compareDocumentPosition(foot) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(tabsIn(foot)).toEqual(["settings"]);
    expect(screen.queryByTestId("overview-bar")).toBeNull();
    expect(screen.queryByTestId("overview-more-list")).toBeNull(); // folded at first
  });

  it("Models says how many run when the watcher knows it, and nothing when none run", async () => {
    api.live = { r1: { reachable: true, served_model: "m-1" } };
    renderOverview();
    const models = () => screen.getByTestId("overview-ways").querySelector('a[data-tab="models"]') as HTMLElement;
    await waitFor(() => expect(within(models()).getByTestId("models-running")).toHaveTextContent("1 running"));
    cleanup();
    api.live = {};
    renderOverview();
    await waitFor(() => expect(api.live).toEqual({}));
    expect(within(models()).queryByTestId("models-running")).toBeNull();
  });
});
