/** /more — its own page: own title, two titled groups, no tab duplicates. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("@/components/layout/AppShell", () => ({
  default: ({ children, mobileTitle }: { children: React.ReactNode; mobileTitle?: string }) => (
    <div data-mobile-title={mobileTitle}>{children}</div>
  ),
}));

const settings = vi.hoisted(() => ({ value: null as unknown }));
vi.mock("@/lib/api", () => ({
  api: {
    settings: {
      get: vi.fn(async () => {
        if (settings.value === null) throw new Error("API 404: Setting not found");
        return { key: "nav.layout", value: settings.value };
      }),
      set: vi.fn(async (key: string, value: unknown) => ({ key, value })),
    },
  },
}));

import MorePage from "../page";
import { useAppStore } from "@/lib/store";
import { navPages } from "@/extensionPoints/navPages";

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MorePage />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  settings.value = null;
  useAppStore.setState({ currentUser: null });
  localStorage.clear();
});

describe("MorePage", () => {
  it("is titled More, not Settings", () => {
    renderPage();
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("More");
    expect(screen.queryByText("Settings")).toBeNull();
    expect(document.querySelector("[data-mobile-title]")).toHaveAttribute("data-mobile-title", "More");
  });

  it("shows the two groups Used most and Others, each titled", () => {
    renderPage();
    const used = screen.getByRole("region", { name: "Used most" });
    const others = screen.getByRole("region", { name: "Others" });
    expect(within(used).getByRole("link", { name: /Agents/ })).toHaveAttribute("href", "/agents");
    expect(within(others).getByRole("link", { name: /Schedule/ })).toHaveAttribute("href", "/schedule");
  });

  it("offers no page the tabs already reach", () => {
    renderPage();
    const hrefs = screen.getAllByRole("link").map((a) => a.getAttribute("href"));
    for (const h of ["/memory", "/skills", "/knowledge", "/runtimes", "/sessions", "/settings"]) {
      expect(hrefs).not.toContain(h);
    }
  });

  // Sabotage probe: render MorePagesSection regardless of `empty` → no link, red.
  it("with nothing placed under More: one line and a link to Settings › Navigation, no blank page", async () => {
    const main = ["chat", "models", "knowledge", "inbox"];
    settings.value = {
      v: 1,
      main,
      more: ["memory", "skills"],
      off: navPages.all().map((p) => p.id).filter((id) => !main.includes(id) && id !== "memory" && id !== "skills"),
    };
    useAppStore.setState({ currentUser: { id: "u1", email: "u@example.test", name: "U", role: "admin" } });
    renderPage();
    const link = await screen.findByTestId("more-empty-link");
    expect(link).toHaveAttribute("href", "/settings?section=navigation");
    expect(screen.getByText(/Nothing stands under More right now/)).toBeInTheDocument();
    expect(screen.queryByTestId("more-pages")).toBeNull();
  });
});
