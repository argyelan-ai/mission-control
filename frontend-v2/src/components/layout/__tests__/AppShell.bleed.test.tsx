/**
 * AppShell — `bleed`: the new chat view (`/chat`) fills the whole room
 * beside the sidebar, edge to edge — no shell padding, no column, no top or
 * bottom inset. Every other page keeps its padding.
 */
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
vi.mock("@/lib/boards", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/boards")>()),
  useBoardsBootstrap: () => {},
}));
import AppShell from "../AppShell";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  usePathname: () => "/chat",
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock("@/lib/api", () => ({
  getToken: () => "t",
  getStoredUser: () => ({ id: "u", username: "demo" }),
  api: {},
}));
vi.mock("@/lib/store", () => ({ useAppStore: () => ({ setCurrentUser: vi.fn() }) }));
vi.mock("@/hooks/useKeyboardShortcuts", () => ({ useKeyboardShortcuts: vi.fn() }));
vi.mock("../MobileNav", () => ({
  __esModule: true,
  default: () => null,
  MobileNavProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock("../ChatDrawer", () => ({ ChatDrawer: () => null, DrawerButton: () => null }));
vi.mock("../ChatSidebar", () => ({ ChatSidebar: () => null }));
vi.mock("../AmbientBackground", () => ({ AmbientBackground: () => null }));
vi.mock("@/components/shared/CommandPalette", () => ({ __esModule: true, default: () => null }));
vi.mock("@/components/shared/ToastRenderer", () => ({ __esModule: true, default: () => null }));
vi.mock("@/components/voice/VoiceWidget", () => ({
  VoiceProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  VoiceOverlay: () => null,
}));
vi.mock("@/components/voice/live/VoiceLiveCall", () => ({ FloatingVoiceCall: () => null }));

describe("AppShell — bleed", () => {
  it("the page is the main area itself: no padding, no column", async () => {
    render(<AppShell fullHeight mobileHideAppBar bleed><div data-testid="page" /></AppShell>);
    const main = (await screen.findByTestId("page")).parentElement!;
    expect(main.tagName).toBe("MAIN");
    expect(main.className).not.toMatch(/(^|\s)(px|pt|pb|md:px|md:pt|lg:px)-/);
    expect(main.className).not.toMatch(/main-content-p/);
    expect(main.className).not.toMatch(/max-w-/);
  });

  it("without it a full-height page keeps the shell's padding and column", async () => {
    render(<AppShell fullHeight mobileHideAppBar><div data-testid="page" /></AppShell>);
    const wrap = (await screen.findByTestId("page")).parentElement!;
    expect(wrap.className).toMatch(/max-w-\[1600px\]/);
    expect(wrap.parentElement!.className).toMatch(/(^|\s)md:px-6(\s|$)/);
  });
});
