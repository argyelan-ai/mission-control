import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AgentCard as Row } from "./AgentCard";
import { collectHelpers, helperReports } from "./helpers";
import type { SubagentRun, ToolEvent } from "@/lib/chatTypes";

const subagentHistory = vi.fn();
vi.mock("@/lib/api", () => ({
  api: { chat: { subagentHistory: (...a: unknown[]) => subagentHistory(...a) } },
}));

/** The row as the helpers line renders it: state from `collectHelpers`. */
function AgentCard(props: { ev: ToolEvent; run?: SubagentRun; agentId: string }) {
  const [helper] = collectHelpers([props.ev], helperReports([props.ev]));
  return <Row {...props} helper={helper} />;
}

function wrap(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

function spawn(overrides: Partial<ToolEvent> = {}): ToolEvent {
  return {
    kind: "tool",
    uuid: "u1",
    ts: "2026-08-22T10:00:00Z",
    name: "Agent",
    title: "Agent: Checks the branch",
    detail: { name: "checker", description: "Checks the branch", subagent_type: "reviewer" },
    toolUseId: "t1",
    result: "Spawned successfully.\nagent_id: pruefer@session-abc\nname: pruefer",
    status: "done",
    stats: null,
    sidechain: false,
    ...overrides,
  } as ToolEvent;
}

const RUN: SubagentRun = {
  runId: "apruefer", name: "checker", agentType: "reviewer",
  description: "Checks the branch", model: "claude-opus-5", color: "green",
  teamName: "session-abc", startedAt: "2026-08-22T10:00:00Z",
};

beforeEach(() => {
  subagentHistory.mockReset();
  subagentHistory.mockResolvedValue({
    events: [{ kind: "message", uuid: "m1", ts: "t", role: "assistant", text: "bin fertig", model: null, sidechain: false }],
    session: { sessionId: "agent-apruefer", live: false, startedAt: null },
    hasMore: false,
    subagent: RUN,
  });
});

describe("AgentCard", () => {
  it("shows name and task without loading the history", () => {
    wrap(<AgentCard ev={spawn()} run={RUN} agentId="a1" />);

    expect(screen.getByText("checker")).toBeInTheDocument();
    expect(screen.getByText(/Checks the branch/)).toBeInTheDocument();
    // Only on expanding — a session can have dozens of jobs.
    expect(subagentHistory).not.toHaveBeenCalled();
  });

  it("loads the log exactly once on expanding", async () => {
    wrap(<AgentCard ev={spawn()} run={RUN} agentId="a1" />);

    fireEvent.click(screen.getByTestId("agent-card-toggle"));

    await waitFor(() => expect(screen.getByText("bin fertig")).toBeInTheDocument());
    expect(subagentHistory).toHaveBeenCalledTimes(1);
    expect(subagentHistory).toHaveBeenCalledWith("a1", "apruefer");
  });

  it("offers no expanding at all without an assigned run", () => {
    // For about half of the jobs no run can be assigned
    // reliably. Then a sparse card is right — a button that opens the
    // log of a FOREIGN job would be wrong.
    wrap(<AgentCard ev={spawn()} agentId="a1" />);

    expect(screen.queryByTestId("agent-card-toggle")).not.toBeInTheDocument();
    expect(screen.getByTestId("agent-card-static")).toBeInTheDocument();
    // The name then comes from the call itself.
    expect(screen.getByText("checker")).toBeInTheDocument();
  });

  it("NEVER prints the spawn metadata", () => {
    // The result of the call contains internal identifiers whose text describes
    // itself as not quotable. It is interpreted as a state,
    // not displayed.
    const { container } = wrap(<AgentCard ev={spawn()} run={RUN} agentId="a1" />);

    expect(container.textContent).not.toContain("agent_id");
    expect(container.textContent).not.toContain("session-abc");
    expect(container.textContent).not.toContain("Spawned successfully");
  });

  it("calls a running job running and a failed one failed", () => {
    const { rerender } = wrap(<AgentCard ev={spawn({ result: null })} run={RUN} agentId="a1" />);
    expect(screen.getByText(/working|arbeitet/i)).toBeInTheDocument();

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    rerender(
      <QueryClientProvider client={qc}>
        <AgentCard ev={spawn({ status: "error" })} run={RUN} agentId="a1" />
      </QueryClientProvider>,
    );
    expect(screen.getByText(/failed|fehlgeschlagen/i)).toBeInTheDocument();
  });

  it("says so when the log cannot be fetched", async () => {
    subagentHistory.mockRejectedValue(new Error("API 404: {\"reason\":\"no_transcript\"}"));
    wrap(<AgentCard ev={spawn()} run={RUN} agentId="a1" />);

    fireEvent.click(screen.getByTestId("agent-card-toggle"));

    await waitFor(() =>
      expect(screen.getByText(/no transcript of its own|kein eigenes Protokoll/i)).toBeInTheDocument(), // lang-de-ok: bilingual label regex
    );
  });
});
