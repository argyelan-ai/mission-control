/**
 * AppShell — `mobileChromeless` (phone chat, 2026-08-19).
 *
 * On the chat screen three bars stacked on top of each other: the
 * app bar at the top (with its own title), the chat head (with the agent name)
 * and the tab bar at the bottom — plus 88 px of padding that the
 * app bar is supposed to keep free. In the Claude app it is ONE bar. The operator
 * decided on the same thing ("we do not need the argyelan.ai header at the very top
 * when we are in the chat").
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

// The heavy neighbours are not up for debate here — they are reduced to
// recognisable placeholders so that the test asks exactly one question:
// is the bar there or not.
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

  it("normally shows the app bar", async () => {
    render(<AppShell fullHeight>inhalt</AppShell>);
    expect(await screen.findByTestId("mobile-appbar")).toBeTruthy();
  });

  it("hides it when the chat screen takes it over", async () => {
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

  it("takes along the padding that only the app bar was supposed to keep free", async () => {
    // Without that, an 88 px hole would stay at the top where the bar used to be —
    // the page would be shorter instead of taller.
    const { container } = render(<AppShell fullHeight mobileChromeless>inhalt</AppShell>);
    await screen.findByText("inhalt");
    const main = container.querySelector("main");
    expect(main?.className).not.toContain("main-content-pt");
  });

  it("leaves the padding when the bar is there", async () => {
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
