import { describe, it, expect, vi, beforeEach } from "vitest";
import type { ReactNode } from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { InstallRequestCard } from "../InstallRequestCard";
import type { Agent, Approval } from "@/lib/types";
import { useAppStore } from "@/lib/store";

const agentsList = vi.fn<() => Promise<Partial<Agent>[]>>();
const approvalsResolve = vi.fn();

vi.mock("@/lib/api", () => ({
  api: {
    agents: { list: () => agentsList() },
    approvals: { resolve: (...args: unknown[]) => approvalsResolve(...args) },
  },
}));

const TARGET_ID = "7d2c8a1e-0000-4000-8000-000000000001";
const REQUESTER_ID = "3f9b6c2d-0000-4000-8000-000000000002";

const mkApproval = (
  overrides: Partial<Approval> = {},
  payload: Record<string, unknown> = {},
): Approval => ({
  id: "a1",
  board_id: "b1",
  agent_id: REQUESTER_ID,
  action_type: "install_skill",
  description: "Install web-performance",
  status: "pending",
  created_at: new Date().toISOString(),
  resolved_at: null,
  resolver_note: null,
  failure_reason: null,
  expires_at: null,
  confidence: null,
  autonomy_level: "L2",
  task_id: null,
  payload: {
    name: "web-performance",
    source: "github:example/skill-web-performance",
    target_agent_id: TARGET_ID,
    requester_agent_id: REQUESTER_ID,
    reason: "Agent failed 3 perf-debug tasks",
    proposed_config: null,
    ...payload,
  },
  ...overrides,
} as Approval);

function wrap(ui: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

beforeEach(() => {
  useAppStore.setState({ currentUser: null });
  agentsList.mockReset();
  approvalsResolve.mockReset();
  agentsList.mockResolvedValue([
    { id: TARGET_ID, name: "Builder" },
    { id: REQUESTER_ID, name: "Scout" },
  ]);
});

describe("InstallRequestCard", () => {
  it("renders package, source and reason", () => {
    wrap(<InstallRequestCard approval={mkApproval()} onResolve={() => {}} />);
    expect(screen.getByText(/github:example/i)).toBeInTheDocument();
    expect(screen.getByText(/3 perf-debug/i)).toBeInTheDocument();
  });

  it("names the requesting agent, not a fixed lead, and resolves UUIDs to names", async () => {
    wrap(<InstallRequestCard approval={mkApproval()} onResolve={() => {}} />);
    const who = await screen.findByTestId("install-requester");
    await waitFor(() => expect(who).toHaveTextContent("Scout"));
    expect(screen.getByTestId("install-target")).toHaveTextContent("Builder");
    expect(screen.queryByText(/Boss/)).toBeNull();
    // No raw UUID anywhere on the card.
    expect(document.body.textContent).not.toContain(TARGET_ID);
    expect(document.body.textContent).not.toContain(REQUESTER_ID);
  });

  it("prefers the names the request carries, falls back to a short id", async () => {
    agentsList.mockResolvedValue([]);
    wrap(
      <InstallRequestCard
        approval={mkApproval({}, { requester_agent_name: "Scout" })}
        onResolve={() => {}}
      />,
    );
    expect(screen.getByTestId("install-requester")).toHaveTextContent("Scout");
    await waitFor(() => expect(agentsList).toHaveBeenCalled());
    expect(screen.getByTestId("install-target")).toHaveTextContent("7d2c8a1e");
    expect(screen.getByTestId("install-target").textContent).not.toContain(TARGET_ID);
  });

  it("says 'for itself' when the requester is the target", () => {
    wrap(
      <InstallRequestCard
        approval={mkApproval({}, { target_agent_id: REQUESTER_ID, requester_agent_name: "Scout" })}
        onResolve={() => {}}
      />,
    );
    expect(screen.getByText(/for itself/i)).toBeInTheDocument();
  });

  it("badge is one whole phrase per action, no mixed words, no bare L2 pill", () => {
    const { unmount } = wrap(<InstallRequestCard approval={mkApproval()} onResolve={() => {}} />);
    expect(screen.getByTestId("install-badge")).toHaveTextContent(/^Install skill$/);
    expect(screen.queryByText("L2")).toBeNull();
    unmount();
    wrap(
      <InstallRequestCard
        approval={mkApproval({ action_type: "uninstall_mcp" })}
        onResolve={() => {}}
      />,
    );
    expect(screen.getByTestId("install-badge")).toHaveTextContent(/^Uninstall MCP server$/);
  });

  it("approve and reject go through the parent once — the card never resolves on its own", () => {
    const onResolve = vi.fn();
    wrap(<InstallRequestCard approval={mkApproval()} onResolve={onResolve} />);
    fireEvent.click(screen.getByRole("button", { name: /approve & install/i }));
    expect(onResolve).toHaveBeenCalledWith("approved", undefined);
    fireEvent.change(screen.getByPlaceholderText(/rejection reason/i), {
      target: { value: "not now" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^reject$/i }));
    expect(onResolve).toHaveBeenLastCalledWith("rejected", "not now");
    expect(onResolve).toHaveBeenCalledTimes(2);
    expect(approvalsResolve).not.toHaveBeenCalled();
  });

  it("shows uninstall label for uninstall_plugin action", () => {
    wrap(
      <InstallRequestCard
        approval={mkApproval({ action_type: "uninstall_plugin" })}
        onResolve={() => {}}
      />,
    );
    expect(screen.getByRole("button", { name: /approve & uninstall/i })).toBeInTheDocument();
  });

  it.each([
    ["applied", /works now/i],
    ["needs_restart", /from the next new chat/i],
    ["not_applied", /not set up for this agent/i],
  ])("after approval shows the per-runtime result %s in plain words", (status, words) => {
    wrap(
      <InstallRequestCard
        approval={mkApproval(
          { status: "approved" },
          { apply: { runtime: "host", harness: "claude-code", status, note: "config not written" } },
        )}
        onResolve={() => {}}
      />,
    );
    const result = screen.getByTestId("install-result");
    expect(result).toHaveTextContent(words);
    if (status === "not_applied") {
      // Next step in the UI language; the raw English note only as a tooltip.
      expect(result).toHaveTextContent(/not supported by the install path yet/i);
      expect(result).not.toHaveTextContent("config not written");
      expect(result.querySelector('[title="config not written"]')).not.toBeNull();
    }
    expect(screen.queryByRole("button", { name: /approve/i })).toBeNull();
  });

  it("after approval without a reported result says so instead of claiming success", () => {
    wrap(
      <InstallRequestCard approval={mkApproval({ status: "approved" })} onResolve={() => {}} />,
    );
    expect(screen.getByTestId("install-result")).toHaveTextContent(/no result reported yet/i);
  });

  it("a failed install shows the failure reason", () => {
    wrap(
      <InstallRequestCard
        approval={mkApproval({ status: "approved", failure_reason: "skill exists" })}
        onResolve={() => {}}
      />,
    );
    const result = screen.getByTestId("install-result");
    expect(result).toHaveTextContent(/not installed/i);
    expect(result).toHaveTextContent("skill exists");
  });

  it("a rejected request shows rejected and the note", () => {
    wrap(
      <InstallRequestCard
        approval={mkApproval({ status: "rejected", resolver_note: "not now" })}
        onResolve={() => {}}
      />,
    );
    const result = screen.getByTestId("install-result");
    expect(result).toHaveTextContent(/rejected/i);
    expect(result).toHaveTextContent("not now");
  });

  const approvedWith = (apply: Record<string, unknown> | Record<string, unknown>[]) =>
    mkApproval({ status: "approved" }, { apply });

  it("a container agent whose harness does not read the files gets the harness hint", () => {
    wrap(
      <InstallRequestCard
        approval={approvedWith({ runtime: "cli-bridge", harness: "codex", status: "not_applied", note: "harness codex does not read MC-managed skill files" })}
        onResolve={() => {}}
      />,
    );
    const result = screen.getByTestId("install-result");
    expect(result).toHaveTextContent(/does not use it yet \(container agent\)/i);
    expect(result).toHaveTextContent(/harness does not read these files/i);
  });

  it.each([
    "settings.json not written: skipped",
    "MCP config sync failed: boom",
    null,
  ])("a container agent whose files were not written (%s) is not told 'installed' or blamed on the harness", (note) => {
    wrap(
      <InstallRequestCard
        approval={approvedWith({ runtime: "cli-bridge", harness: "claude", status: "not_applied", note })}
        onResolve={() => {}}
      />,
    );
    const result = screen.getByTestId("install-result");
    expect(result).toHaveTextContent(/files could not be written/i);
    expect(result).toHaveTextContent(/install log/i);
    expect(result).not.toHaveTextContent(/installed/i);
    expect(result).not.toHaveTextContent(/harness/i);
  });

  it("a host agent is told plainly that the install path does not support it yet", () => {
    wrap(
      <InstallRequestCard
        approval={approvedWith({ runtime: "host", status: "not_applied", note: "host agent config files are not written" })}
        onResolve={() => {}}
      />,
    );
    const result = screen.getByTestId("install-result");
    expect(result).toHaveTextContent(/host agents are not supported by the install path yet/i);
    expect(result).not.toHaveTextContent(/regenerate/i);
    expect(result).not.toHaveTextContent(/^installed/i);
  });

  it("an expired request does not claim it was approved", () => {
    wrap(<InstallRequestCard approval={mkApproval({ status: "expired" })} onResolve={() => {}} />);
    const result = screen.getByTestId("install-result");
    expect(result).toHaveTextContent(/expired/i);
    expect(result).not.toHaveTextContent(/approved/i);
  });

  it("an unknown or missing runtime leaves no empty or raw brackets", () => {
    wrap(
      <InstallRequestCard
        approval={approvedWith([
          { runtime: null, status: "needs_restart" },
          { runtime: "weird", status: "applied" },
        ])}
        onResolve={() => {}}
      />,
    );
    const result = screen.getByTestId("install-result");
    expect(result.textContent).not.toContain("()");
    expect(result.textContent).not.toContain("weird");
    expect(result).toHaveTextContent(/from the next new chat\./i);
    expect(result).toHaveTextContent(/works now\./i);
  });

  it("a missing agent id reads as 'unknown', not '?'", async () => {
    agentsList.mockResolvedValue([]);
    wrap(
      <InstallRequestCard
        approval={mkApproval({}, { target_agent_id: undefined, requester_agent_name: "Scout" })}
        onResolve={() => {}}
      />,
    );
    await waitFor(() => expect(agentsList).toHaveBeenCalled());
    const target = screen.getByTestId("install-target");
    expect(target).toHaveTextContent(/unknown/i);
    expect(target.textContent).not.toContain("?");
  });

  it("approve and reject are full touch targets on a phone", () => {
    wrap(<InstallRequestCard approval={mkApproval()} onResolve={() => {}} />);
    for (const name of [/approve & install/i, /^reject$/i]) {
      expect(screen.getByRole("button", { name }).className).toContain("min-h-[44px]");
    }
  });

  describe("role-aware actions", () => {
    const asRole = (role: string) =>
      useAppStore.setState({ currentUser: { id: "u1", email: "u@mc.local", name: "U", role } });

    it("a viewer sees no approve/reject buttons, only the operator note", () => {
      asRole("viewer");
      const onResolve = vi.fn();
      wrap(<InstallRequestCard approval={mkApproval()} onResolve={onResolve} />);
      expect(screen.queryByRole("button", { name: /approve & install/i })).toBeNull();
      expect(screen.queryByRole("button", { name: /^reject$/i })).toBeNull();
      expect(screen.queryByPlaceholderText(/rejection reason/i)).toBeNull();
      expect(screen.getByTestId("install-operator-only")).toHaveTextContent(
        "Only the operator can approve this request.",
      );
      expect(onResolve).not.toHaveBeenCalled();
    });

    it.each(["operator", "admin"])("%s keeps both buttons and no note", (role) => {
      asRole(role);
      wrap(<InstallRequestCard approval={mkApproval()} onResolve={() => {}} />);
      expect(screen.getByRole("button", { name: /approve & install/i })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /^reject$/i })).toBeInTheDocument();
      expect(screen.queryByTestId("install-operator-only")).toBeNull();
    });

    it("a viewer still sees the result of a decided request", () => {
      asRole("viewer");
      wrap(<InstallRequestCard approval={mkApproval({ status: "rejected" })} onResolve={() => {}} />);
      expect(screen.getByTestId("install-result")).toBeInTheDocument();
      expect(screen.queryByTestId("install-operator-only")).toBeNull();
    });
  });
});
