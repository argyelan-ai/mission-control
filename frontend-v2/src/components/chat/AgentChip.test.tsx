/**
 * AgentChip — the "New chat" draft's agent chip (concept P4): its sentence
 * says who answers, or honestly that the old chat opens; its menu has
 * "New chat", the dimmed "Only one chat" and "New group".
 */
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AgentChip, agentModelLabel, type ChipAgent } from "./AgentChip";
import type { NewChatAgent, NewChatChoices } from "@/lib/chatList";
import { RUNTIME_ROWS_QUERY_KEY } from "@/lib/runtimeRows";

const alpha: NewChatAgent = { id: "s", name: "Alpha", status: "idle", agent_runtime: "cli-bridge", container_state: "running", can_start_chat: true };
const lead: NewChatAgent = { id: "b", name: "Lead", status: "idle", agent_runtime: "host" };

function renderChip(over: Partial<React.ComponentProps<typeof AgentChip>> = {}) {
  const props = {
    agent: alpha,
    choices: { canStart: [alpha], onlyOne: [lead] } as NewChatChoices,
    newChatsOn: true,
    onPick: vi.fn(),
    onOpenOwnChat: vi.fn(),
    onNewGroup: vi.fn(),
    ...over,
  };
  render(<AgentChip {...props} />);
  return props;
}

describe("AgentChip", () => {
  it("names who answers the new chat", () => {
    renderChip();
    const chip = screen.getByTestId("agent-chip-button");
    expect(chip).toHaveTextContent("With Alpha");
    expect(chip).toHaveAttribute("data-mode", "new");
  });

  it("the chip's box takes no negative margin: one made its shrink-to-fit box 8 px narrower than the name, which was cut (\"With N…\", measured live 23.12.)", () => {
    renderChip();
    const chip = screen.getByTestId("agent-chip-button");
    expect(chip.className).not.toMatch(/(^|\s)-m[xl]-/);
    expect(chip.parentElement!.className).not.toMatch(/(^|\s)px-/);
  });

  it("new chats off: says so before anything is typed", () => {
    renderChip({ newChatsOn: false, choices: { canStart: [], onlyOne: [alpha, lead] } });
    const chip = screen.getByTestId("agent-chip-button");
    expect(chip).toHaveTextContent("New chats are off — your chat with Alpha opens.");
    expect(chip).toHaveAttribute("data-mode", "off");
  });

  it("an agent with only one chat (new chats on): says that chat opens", () => {
    renderChip({ agent: lead, choices: { canStart: [], onlyOne: [lead] } });
    expect(screen.getByTestId("agent-chip-button")).toHaveTextContent("Lead has only one chat — it opens.");
  });

  it("nobody alive: says so, the menu still offers a new group", async () => {
    const user = userEvent.setup();
    const props = renderChip({ agent: null, choices: { canStart: [], onlyOne: [] } });
    expect(screen.getByTestId("agent-chip-button")).toHaveTextContent("No agent is running right now.");
    await user.click(screen.getByTestId("agent-chip-button"));
    await user.click(screen.getByTestId("agent-chip-new-group"));
    expect(props.onNewGroup).toHaveBeenCalledTimes(1);
  });

  it("menu: a 'New chat' row picks the agent, a dimmed row opens its own chat", async () => {
    const user = userEvent.setup();
    const props = renderChip();
    await user.click(screen.getByTestId("agent-chip-button"));
    const menu = screen.getByTestId("agent-chip-menu");
    expect(within(menu).getByTestId("agent-chip-section-new")).toHaveTextContent("New chat");
    expect(within(menu).getByTestId("agent-chip-section-only-one")).toHaveTextContent("Only one chat");
    await user.click(within(menu).getByTestId("agent-chip-row"));
    expect(props.onPick).toHaveBeenCalledWith("s");

    await user.click(screen.getByTestId("agent-chip-button"));
    await user.click(within(screen.getByTestId("agent-chip-menu")).getByTestId("agent-chip-row-dimmed"));
    expect(props.onOpenOwnChat).toHaveBeenCalledWith("b");
  });

  it("each row: the harness icon, the name and the bound model below", async () => {
    const user = userEvent.setup();
    const beta: ChipAgent = { ...alpha, id: "sp", name: "Beta", harness: "omp", model: "mc-openai/GLM-5.3-Flash-EXL3" };
    const boss: ChipAgent = { ...lead, id: "bo", name: "Gamma", harness: "claude", model: "claude-opus-5" };
    renderChip({ agent: beta, choices: { canStart: [beta], onlyOne: [boss] } });
    await user.click(screen.getByTestId("agent-chip-button"));
    const menu = screen.getByTestId("agent-chip-menu");

    const row = within(menu).getByTestId("agent-chip-row");
    expect(within(row).getByTestId("agent-chip-harness")).toHaveAttribute("data-harness", "omp");
    expect(within(row).getByTestId("agent-chip-harness").querySelector("svg")).not.toBeNull();
    expect(within(row).getByTestId("agent-chip-name")).toHaveTextContent("Beta");
    // The provider path is cut the way the composer's speed line cuts it.
    expect(within(row).getByTestId("agent-chip-model")).toHaveTextContent(/^GLM-5\.3-Flash-EXL3$/);

    const dimmed = within(menu).getByTestId("agent-chip-row-dimmed");
    expect(within(dimmed).getByTestId("agent-chip-harness")).toHaveAttribute("data-harness", "claude");
    expect(within(dimmed).getByTestId("agent-chip-model")).toHaveTextContent("claude-opus-5");
    expect(dimmed).toHaveTextContent("opens your chat");
  });

  it("a row without a known model has no second line — never 'undefined'", async () => {
    const user = userEvent.setup();
    const bare: ChipAgent = { ...alpha, id: "x", name: "Bare", harness: null, model: null, runtime_id: null };
    renderChip({ agent: bare, choices: { canStart: [bare], onlyOne: [{ ...lead, model: null }] } });
    await user.click(screen.getByTestId("agent-chip-button"));
    const menu = screen.getByTestId("agent-chip-menu");
    const row = within(menu).getByTestId("agent-chip-row");
    expect(within(row).queryByTestId("agent-chip-model")).toBeNull();
    expect(within(row).queryByTestId("agent-chip-harness")).toBeNull();
    expect(menu).not.toHaveTextContent(/undefined|null/);
    // The dimmed row keeps its sentence, without a model in front.
    expect(within(menu).getByTestId("agent-chip-row-dimmed")).toHaveTextContent("opens your chat with Lead");
  });

  it("no model on the agent: the bound runtime's model fills in (same chain as the speed line)", async () => {
    const user = userEvent.setup();
    const grok: ChipAgent = { ...alpha, id: "g", name: "Delta", harness: "grok", model: null, runtime_id: "rt-grok" };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    qc.setQueryData(RUNTIME_ROWS_QUERY_KEY, { runtimes: [{ id: "rt-grok", display_name: "Grok 4.5 (xAI Cloud)", model_identifier: "grok-4.5" }] });
    render(
      <QueryClientProvider client={qc}>
        <AgentChip agent={grok} choices={{ canStart: [grok], onlyOne: [] }} newChatsOn onPick={vi.fn()} onOpenOwnChat={vi.fn()} onNewGroup={vi.fn()} />
      </QueryClientProvider>,
    );
    await user.click(screen.getByTestId("agent-chip-button"));
    const row = within(screen.getByTestId("agent-chip-menu")).getByTestId("agent-chip-row");
    expect(within(row).getByTestId("agent-chip-model")).toHaveTextContent("grok-4.5");
  });

  it("the chip shows the draft agent's harness icon before the name", () => {
    const boss: ChipAgent = { ...alpha, name: "Gamma", harness: "claude" };
    renderChip({ agent: boss, choices: { canStart: [boss], onlyOne: [] } });
    const chip = screen.getByTestId("agent-chip-button");
    const icon = within(chip).getByTestId("agent-chip-harness");
    expect(icon).toHaveAttribute("data-harness", "claude");
    // Icon first, then the sentence.
    expect(chip.firstElementChild).toBe(icon);
  });

  it("agentModelLabel: agent model first, runtime model second, nothing → null", () => {
    expect(agentModelLabel({ model: "custom:mc-openai/qwen38" }, { model_identifier: "x" })).toBe("qwen38");
    expect(agentModelLabel({ model: null }, { model_identifier: "grok-4.5" })).toBe("grok-4.5");
    expect(agentModelLabel({ model: "  " }, null)).toBeNull();
    expect(agentModelLabel({}, null)).toBeNull();
  });
});
