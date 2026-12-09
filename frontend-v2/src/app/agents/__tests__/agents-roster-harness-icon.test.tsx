/**
 * Agents roster — the row's leading icon is the harness mark (operator, 28.11.:
 * "anstatt die agent icons die harness icon anzeigen nur"). One icon per row,
 * no second harness chip beside the name. Without a harness the agent's own
 * icon stays as the fallback.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { Agent } from "@/lib/types";

vi.mock("@/components/layout/AppShell", () => ({
  default: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));
vi.mock("@/lib/sse", async (orig) => ({ ...(await orig<typeof import("@/lib/sse")>()), useAgentStream: () => {} }));

import AgentsPage from "../page";

const agent = (over: Partial<Agent>): Agent =>
  ({
    id: "a", name: "Alpha", role: "developer", status: "idle", operational_mode: "active",
    provision_status: "provisioned", agent_runtime: "cli-bridge", runtime_id: null,
    context_tokens: null, context_max: 1_048_576, total_tasks_completed: 0, scopes: [],
    heartbeat_config: { interval: "5m" }, ...over,
  }) as Agent;

function rowOf(link: HTMLElement): HTMLElement {
  return link.parentElement as HTMLElement;
}

describe("Agents roster harness icon", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(api.boards, "list").mockResolvedValue([] as never);
    vi.spyOn(api.agents, "list").mockResolvedValue([
      agent({ id: "h", name: "Herm", harness: "hermes", emoji: "bot" } as Partial<Agent>),
      agent({ id: "n", name: "Plain", emoji: "zap" } as Partial<Agent>),
    ]);
  });

  it("shows the harness mark as the only leading icon, with a label", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={qc}><AgentsPage /></QueryClientProvider>);

    const row = rowOf(await screen.findByRole("link", { name: "Open agent: Herm" }));
    const marks = row.querySelectorAll('[data-harness-mark]');
    expect(marks.length).toBe(1);
    expect(marks[0].getAttribute("data-harness-mark")).toBe("hermes");
    const slot = row.querySelector('[data-testid="agent-row-icon"]') as HTMLElement;
    expect(slot).not.toBeNull();
    expect(slot.contains(marks[0])).toBe(true);
    expect(slot.getAttribute("title")).toBe("Hermes");
  });

  it("keeps the agent's own icon when no harness is set", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={qc}><AgentsPage /></QueryClientProvider>);

    const row = rowOf(await screen.findByRole("link", { name: "Open agent: Plain" }));
    expect(row.querySelector('[data-harness-mark]')).toBeNull();
    const slot = row.querySelector('[data-testid="agent-row-icon"]') as HTMLElement;
    expect(slot.querySelector("svg")).not.toBeNull();
  });
});
