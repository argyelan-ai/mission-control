/**
 * AppShell — `mobileChromeless` (Handy-Chat, 19.08.2026).
 *
 * Auf dem Chat-Bildschirm stapelten sich drei Leisten übereinander: die
 * App-Leiste oben (mit eigenem Titel), der Chat-Kopf (mit dem Agentennamen)
 * und die Tab-Leiste unten — dazu eine Polsterung von 88 px, die die
 * App-Leiste freihalten soll. In der Claude-App ist es EINE Leiste. Operator
 * hat sich für dasselbe entschieden ("das argyelan.ai header ganz oben
 * brauchen wir nicht wenn man im chat ist").
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
vi.mock("@/lib/boards", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/boards")>()),
  useBoardsBootstrap: () => {},
}));
import AppShell from "../AppShell";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  usePathname: () => "/sessions",
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock("@/lib/api", () => ({
  getToken: () => "t",
  getStoredUser: () => ({ id: "u", username: "mark" }),
  api: {},
}));

vi.mock("@/lib/store", () => ({
  useAppStore: () => ({ setCurrentUser: vi.fn() }),
}));

vi.mock("@/hooks/useKeyboardShortcuts", () => ({ useKeyboardShortcuts: vi.fn() }));

// Die schweren Nachbarn stehen hier nicht zur Debatte — sie werden auf
// erkennbare Platzhalter reduziert, damit der Test genau eine Frage stellt:
// ist die Leiste da oder nicht.
vi.mock("../MobileNav", () => ({
  __esModule: true,
  default: () => <div data-testid="mobile-appbar" />,
  MobileNavProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
// No bottom dock any more (operator decision 04.12.2026): what used to be
// mocked here as the tab bar is checked for absence below, against the real
// shell — its count and recent-chat hooks are stubbed so nothing fetches.
vi.mock("@/hooks/useWaitingCount", () => ({ useWaitingCount: () => 2 }));
vi.mock("@/hooks/useKeyboardOpen", () => ({ useKeyboardOpen: () => false }));
vi.mock("../ChatDrawer", () => ({ ChatDrawer: () => null, DrawerButton: () => null }));
vi.mock("../ChatSidebar", () => ({ ChatSidebar: () => null }));
vi.mock("../Sidebar", () => ({ __esModule: true, default: () => null }));
vi.mock("../WorkspaceSwitcher", () => ({ __esModule: true, default: () => null }));
vi.mock("../StatusBar", () => ({ __esModule: true, default: () => null }));
vi.mock("../TopBar", () => ({ __esModule: true, default: () => null }));
vi.mock("../AmbientBackground", () => ({ AmbientBackground: () => null }));
vi.mock("@/components/shared/CommandPalette", () => ({ __esModule: true, default: () => null }));
vi.mock("@/components/shared/ToastRenderer", () => ({ __esModule: true, default: () => null }));
vi.mock("@/components/voice/VoiceWidget", () => ({
  VoiceProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  VoiceOverlay: () => null,
}));

describe("AppShell — mobileChromeless", () => {
  beforeEach(() => vi.clearAllMocks());

  it("zeigt normalerweise die App-Leiste", async () => {
    render(<AppShell fullHeight>inhalt</AppShell>);
    expect(await screen.findByTestId("mobile-appbar")).toBeTruthy();
  });

  it("blendet sie aus, wenn der Chat-Bildschirm sie übernimmt", async () => {
    render(<AppShell fullHeight mobileChromeless>inhalt</AppShell>);
    await screen.findByText("inhalt");
    expect(screen.queryByTestId("mobile-appbar")).toBeNull();
  });

  it.each([
    ["scrolling page", {}],
    ["full-height page", { fullHeight: true }],
    ["chat screen", { fullHeight: true, mobileHideAppBar: true }],
  ])("renders no bottom dock on the phone (%s) — the drawer is the one menu", async (_name, props) => {
    // Operator decision 04.12.2026: Chat · Models · Knowledge and the badge
    // live in the drawer behind the sidebar icon; nothing sits at the bottom.
    const { container } = render(<AppShell {...props}>inhalt</AppShell>);
    await screen.findByText("inhalt");
    expect(screen.queryByTestId("mobile-tab-bar")).toBeNull();
    expect(container.querySelector("[data-tab]")).toBeNull();
    expect(container.querySelector("nav")).toBeNull();
  });

  it("a scrolling page keeps the home-indicator strip free itself (the dock did that before)", async () => {
    const { container } = render(<AppShell>inhalt</AppShell>);
    await screen.findByText("inhalt");
    expect(container.querySelector("main")?.className).toContain("main-content-pb-safe");
  });

  it("the chat screen leaves the strip to the composer — no second reservation", async () => {
    const { container } = render(
      <AppShell fullHeight mobileHideAppBar>
        inhalt
      </AppShell>,
    );
    await screen.findByText("inhalt");
    expect(container.querySelector("main")?.className).not.toContain("main-content-pb-safe");
  });

  it("nimmt die Polsterung mit, die nur die App-Leiste freihalten sollte", async () => {
    // Ohne das bliebe oben ein 88-px-Loch stehen, wo vorher die Leiste war —
    // die Seite waere kuerzer statt hoeher.
    const { container } = render(<AppShell fullHeight mobileChromeless>inhalt</AppShell>);
    await screen.findByText("inhalt");
    const main = container.querySelector("main");
    expect(main?.className).not.toContain("main-content-pt");
  });

  it("laesst die Polsterung stehen, wenn die Leiste da ist", async () => {
    const { container } = render(<AppShell fullHeight>inhalt</AppShell>);
    await screen.findByText("inhalt");
    const main = container.querySelector("main");
    expect(main?.className).toContain("main-content-pt");
  });

  it("lets page overlays stack above the fixed mobile app bar", async () => {
    // The mobile app bar is `fixed z-40` at the shell's root. A `z-10` on the
    // main-content wrapper boxed every page overlay (z-40/z-50) into a lower
    // stacking context, so the app bar stayed lit and tappable on top of
    // modals — a tap on a dialog's close X hit the voice button instead.
    const { container } = render(<AppShell fullHeight>inhalt</AppShell>);
    await screen.findByText("inhalt");
    const wrapper = container.querySelector("main")?.parentElement;
    expect(wrapper).toBeTruthy();
    expect(wrapper!.className).not.toMatch(/(^|\s)z-/);
  });
});
