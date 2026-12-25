/**
 * Every chat header in the shell has the same left control — the back arrow
 * to the overview (operator picture 25.12.2026, `eine-uebersicht`), the same
 * step as the system's edge swipe. A head's header passes its own back.
 */
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

vi.mock("@/components/layout/useNavBadges", () => ({ useNavBadges: () => ({ waiting: 0, olderWaiting: 0, inbox: 0 }) }));
vi.mock("@/hooks/useNavLayout", () => ({ useNavLayout: () => ({ layout: { main: [], more: [], off: [] } }) }));
vi.mock("next/navigation", () => ({
  usePathname: () => "/sessions",
  useRouter: () => ({ replace: vi.fn(), push: vi.fn(), back: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

import { MobileNavProvider } from "@/components/layout/MobileNav";
import { HeadChatHeader } from "../HeadChatHeader";
import type { HeadRun } from "@/lib/heads";

const RUN: HeadRun = {
  run_id: "r1", task_id: "t1", title: "Fix login", harness: "claude", runtime_slug: "anthropic",
  model: null, repo_full_name: null, branch: null, mode: "fresh", restarted_from: null, box_keys: [],
  created_at: "2026-11-18T10:00:00Z", started_at: "2026-11-18T10:00:00Z", exited_at: null, state: "running",
  reason: null, silent_s: null, heartbeat_stale: false, step: null, question: null, pr_url: null, tmux: null,
  run_record: false, task_deleted: false,
};

describe("HeadChatHeader in the shell", () => {
  it("shows the back arrow to the overview, phone only, and it takes the chat's own back", async () => {
    const onBack = vi.fn();
    render(
      <MobileNavProvider>
        <HeadChatHeader head={RUN} onBack={onBack} />
      </MobileNavProvider>,
    );
    const arrow = screen.getByTestId("back-to-overview");
    expect(arrow.className).toContain("md:hidden");
    expect(screen.queryByTestId("drawer-button")).toBeNull();
    await userEvent.click(arrow);
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it("keeps the back chevron outside the shell", () => {
    render(<HeadChatHeader head={RUN} onBack={vi.fn()} />);
    expect(screen.getByTestId("head-chat-back")).toBeInTheDocument();
    expect(screen.queryByTestId("back-to-overview")).toBeNull();
  });
});
