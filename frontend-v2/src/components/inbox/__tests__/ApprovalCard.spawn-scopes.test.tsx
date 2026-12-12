/**
 * A card that creates an agent shows the exact scope list the new agent
 * gets (Jarvis plan PR V). Without an explicit list the backend refuses the
 * approve, so the card says so and offers only "Reject".
 */
import { describe, it, expect, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { ApprovalCard } from "../ApprovalCard";
import type { Approval } from "@/lib/types";

const mk = (payload: Record<string, unknown>): Approval =>
  ({
    id: "a1", board_id: "b1", agent_id: "agent-1", action_type: "spawn_agent",
    description: "Lead wants to create a new agent 'Scout' (researcher)", status: "pending",
    created_at: new Date().toISOString(), resolved_at: null, resolver_note: null, failure_reason: null,
    expires_at: null, confidence: null, autonomy_level: null, task_id: null, payload,
  }) as Approval;

describe("ApprovalCard — agent creation shows its scopes", () => {
  it("lists every scope the new agent gets", () => {
    render(
      <ApprovalCard
        approval={mk({ name: "Scout", role: "researcher", scopes: ["knowledge:read", "chat:write"] })}
        onResolve={vi.fn()}
      />,
    );
    expect(screen.getByText("Create agent")).toBeInTheDocument();
    const list = screen.getByTestId("spawn-scopes");
    expect(within(list).getByText("Rights the new agent gets (2)")).toBeInTheDocument();
    const items = within(list).getAllByRole("listitem").map((li) => li.textContent);
    expect(items).toEqual(["knowledge:read", "chat:write"]);
    expect(screen.getByRole("button", { name: /Approve/ })).toBeEnabled();
  });

  it("without a scope list it warns and cannot be approved", () => {
    const onResolve = vi.fn();
    render(<ApprovalCard approval={mk({ name: "Scout", role: "researcher" })} onResolve={onResolve} />);
    expect(screen.getByTestId("spawn-scopes-missing")).toHaveTextContent(
      "No explicit rights list. Reject it and ask for one.",
    );
    expect(screen.getByRole("button", { name: /Approve/ })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Reject/ })).toBeEnabled();
  });

  it("an empty list counts as missing", () => {
    render(<ApprovalCard approval={mk({ name: "Scout", role: "researcher", scopes: [] })} onResolve={vi.fn()} />);
    expect(screen.getByTestId("spawn-scopes-missing")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Approve/ })).toBeDisabled();
  });

  it("other cards show no scope block", () => {
    render(
      <ApprovalCard
        approval={{ ...mk({ scopes: ["tasks:read"] }), action_type: "config_change" } as Approval}
        onResolve={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("spawn-scopes")).toBeNull();
    expect(screen.queryByTestId("spawn-scopes-missing")).toBeNull();
  });
});
