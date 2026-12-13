import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StartStep } from "../steps/StartStep";
import { initialWizardState } from "../types";

vi.mock("@/lib/api", () => ({
  api: {
    agentTemplates: {
      list: vi.fn(async () => [
        { id: "t1", name: "Strategist", emoji: "🧠", role: "planner", default_model: "m", soul_md: "s", skills: [], skill_filter: null, cli_plugins: null, scopes: ["tasks:read"], is_builtin: true, created_at: "", updated_at: "" },
      ]),
    },
    agents: { list: vi.fn(async () => []), get: vi.fn() },
  },
}));

function wrap(ui: React.ReactNode) {
  const qc = new QueryClient();
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("StartStep", () => {
  it("selecting a template loads its fields into state", async () => {
    const update = vi.fn();
    const state = { ...initialWizardState(null), startMode: "template" as const };
    wrap(<StartStep state={state} update={update} boards={[]} goNext={() => {}} goBack={() => {}} />);
    fireEvent.click(screen.getByText("Template"));
    await waitFor(() => expect(screen.getByText("Strategist")).toBeTruthy());
    // The role code renders as its catalog label, never the raw code.
    expect(screen.getByText("Planner")).toBeTruthy();
    expect(screen.queryByText("planner")).toBeNull();
    fireEvent.click(screen.getByText("Strategist"));
    expect(update).toHaveBeenCalledWith(
      expect.objectContaining({ templateId: "t1", name: "Strategist", scopes: ["tasks:read"] })
    );
  });

  it("custom mode is selected by default and sets startMode custom", () => {
    const update = vi.fn();
    wrap(<StartStep state={initialWizardState(null)} update={update} boards={[]} goNext={() => {}} goBack={() => {}} />);
    fireEvent.click(screen.getByText("Custom"));
    expect(update).toHaveBeenCalledWith(expect.objectContaining({ startMode: "custom" }));
  });

  it("switching mode resets previously prefilled fields (no stale state)", () => {
    const update = vi.fn();
    const state = {
      ...initialWizardState(null),
      startMode: "template" as const,
      templateId: "t1",
      name: "Strategist",
      emoji: "🧠",
      role: "planner",
      soulMd: "s",
      scopes: ["tasks:read"],
      model: "m",
      agentRuntime: "host" as const,
      harness: "claude" as const,
      runtimeId: "rt1",
    };
    wrap(<StartStep state={state} update={update} boards={[]} goNext={() => {}} goBack={() => {}} />);
    fireEvent.click(screen.getByText("Custom"));
    expect(update).toHaveBeenCalledWith(
      expect.objectContaining({
        startMode: "custom",
        templateId: null,
        sourceAgentId: null,
        name: "",
        emoji: "",
        role: "",
        soulMd: null,
        scopes: [],
        model: "",
        agentRuntime: "cli-bridge",
        harness: null,
        runtimeId: "",
        skillFilter: null,
        cliPlugins: null,
      })
    );
  });
});
