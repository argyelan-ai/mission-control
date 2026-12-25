import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

const state = vi.hoisted(() => ({
  counts: { waiting: 0, olderWaiting: 0, inbox: 0 } as Record<"waiting" | "olderWaiting" | "inbox", number>,
  layout: {
    main: [] as { menu?: { badge?: "waiting" | "olderWaiting" | "inbox" } }[],
    more: [] as { menu?: { badge?: "waiting" | "olderWaiting" | "inbox" } }[],
    off: [] as { menu?: { badge?: "waiting" | "olderWaiting" | "inbox" } }[],
  },
}));

vi.mock("../useNavBadges", () => ({ useNavBadges: () => state.counts }));
vi.mock("@/hooks/useNavLayout", () => ({ useNavLayout: () => ({ layout: state.layout }) }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ back: vi.fn(), replace: vi.fn(), push: vi.fn() }) }));

import { BackToOverview } from "../BackToOverview";

const classes = (el: Element) => el.className.split(/\s+/);

describe("BackToOverview — the waiting dot", () => {
  it("shows the dot with a count and its name says it", () => {
    state.counts = { waiting: 2, olderWaiting: 0, inbox: 0 };
    state.layout = { main: [{ menu: { badge: "waiting" } }], more: [], off: [] };
    render(<BackToOverview />);
    const button = screen.getByTestId("back-to-overview");
    expect(classes(button)).toContain("relative");
    const dot = screen.getByTestId("back-dot");
    expect(dot).toHaveAttribute("aria-hidden", "true");
    expect(classes(dot)).toEqual(
      expect.arrayContaining(["absolute", "top-2", "right-2", "size-2", "rounded-full", "bg-ui-warn"]),
    );
    expect(button).toHaveAccessibleName("Back to overview, 2 waiting for you");
  });

  it("counts what waits behind a page under More too", () => {
    state.counts = { waiting: 1, olderWaiting: 0, inbox: 2 };
    state.layout = { main: [{ menu: { badge: "waiting" } }], more: [{ menu: { badge: "inbox" } }], off: [] };
    render(<BackToOverview />);
    expect(screen.getByTestId("back-to-overview")).toHaveAccessibleName("Back to overview, 3 waiting for you");
  });

  it("shows no dot at 0", () => {
    state.counts = { waiting: 0, olderWaiting: 0, inbox: 0 };
    state.layout = { main: [{ menu: { badge: "waiting" } }], more: [], off: [] };
    render(<BackToOverview />);
    expect(screen.queryByTestId("back-dot")).toBeNull();
    expect(screen.getByTestId("back-to-overview")).toHaveAccessibleName("Back to overview");
  });

  it("shows no dot for a page that is switched off", () => {
    state.counts = { waiting: 1, olderWaiting: 3, inbox: 2 };
    state.layout = {
      main: [],
      more: [],
      off: [{ menu: { badge: "inbox" } }, { menu: { badge: "olderWaiting" } }],
    };
    render(<BackToOverview />);
    expect(screen.queryByTestId("back-dot")).toBeNull();
    expect(screen.getByTestId("back-to-overview")).toHaveAccessibleName("Back to overview");
  });
});
