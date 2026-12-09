/**
 * The Skills page has three tabs: Skills, CLI Plugins and MCP Servers.
 * The Installer tab (a shell for a dedicated installer agent) is gone; an old
 * link such as /skills?tab=installer must still open the page on its default
 * tab instead of an empty or broken view.
 */
import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("next/navigation", () => ({
  usePathname: () => "/skills",
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useSearchParams: () => new URLSearchParams("tab=installer"),
}));
vi.mock("@/components/layout/AppShell", () => ({
  __esModule: true,
  default: ({ children }: { children: React.ReactNode }) => <div data-testid="shell">{children}</div>,
}));
vi.mock("@/lib/api", () => ({
  api: {
    skills: { list: vi.fn(async () => ({ skills: [{ name: "mc-example", key: "mc-example" }], total: 1 })) },
    mcpServers: { list: vi.fn(async () => []) },
    agents: { list: vi.fn(async () => []) },
  },
}));

import SkillsPage from "../page";

function renderPage() {
  window.history.replaceState(null, "", "/skills?tab=installer");
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <SkillsPage />
    </QueryClientProvider>,
  );
}

describe("Skills page tabs", () => {
  it("offers Skills, CLI Plugins and MCP Servers, and no Installer tab", () => {
    renderPage();
    const tabs = screen.getAllByRole("button").map((b) => b.textContent?.trim() ?? "");
    expect(tabs.some((t) => t.startsWith("Skills"))).toBe(true);
    expect(tabs).toContain("CLI Plugins");
    expect(tabs).toContain("MCP Servers");
    expect(screen.queryByRole("button", { name: /installer/i })).not.toBeInTheDocument();
  });

  it("an old ?tab=installer link opens the default Skills tab", async () => {
    renderPage();
    expect(screen.getByRole("textbox", { name: "Search skills" })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByText("MC Custom")).toBeInTheDocument());
    expect(screen.queryByText(/start installer/i)).not.toBeInTheDocument();
  });
});
