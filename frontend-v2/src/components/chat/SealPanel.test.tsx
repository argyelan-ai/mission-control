/**
 * The seal of a sealed place in its chat (ADR-110 7a): the phone ⋯ sheet and
 * the desktop header offer the `seal` panel only for a sealed agent (its
 * capability, never its name); the panel says in words what the place may
 * read, offers no switch, and "Unseal" is admin-only behind a confirmation
 * that says what changes.
 *
 * Sabotage probes: drop `appliesTo` from the `seal` entry, offer the Unseal
 * button without `isAdmin`, call the unseal route without the confirm step,
 * or drop a capability word → these cases go red.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import en from "../../../messages/en.json";
import de from "../../../messages/de.json";

const apiMock = vi.hoisted(() => ({
  agents: { seal: vi.fn(), unseal: vi.fn() },
}));
vi.mock("@/lib/api", () => ({ api: apiMock }));
const roleMock = vi.hoisted(() => ({ role: "admin" }));
vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => roleMock.role === "admin" }));
vi.mock("@/lib/notify", () => ({ notify: { success: vi.fn(), error: vi.fn() } }));

import { SealPanel } from "./SealPanel";
import { ChatOptionsSheet } from "./ChatOptionsSheet";
import { HeaderPanelButtons } from "./PanelButtons";
import { effortReasonText } from "./Composer";
import { panelFits, panelsFor, SEAL_PANEL } from "@/extensionPoints/chatPanels";

const SEAL = {
  sealed: true,
  read: ["tasks", "projects", "deliverables", "agents", "boxes", "extensions"],
  may: ["own_chats"],
  model: "qwen-local",
  thinking: "off",
  state: "running",
  case: null,
  provisioned: true,
};

function wrap(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

const sealedAgent = { id: "a1", name: "Hand", sealed: true };
const fleetAgent = { id: "a2", name: "Coder", sealed: false };

beforeEach(() => {
  roleMock.role = "admin";
  apiMock.agents.seal.mockReset().mockResolvedValue(SEAL);
  apiMock.agents.unseal.mockReset().mockResolvedValue({ id: "a1", sealed: false, ok: true });
});

describe("seal panel is offered by capability", () => {
  it("only a sealed agent gets the seal panel, in the registry and both surfaces", () => {
    expect(panelsFor("agent", "header", sealedAgent).map((p) => p.id)).toContain(SEAL_PANEL);
    expect(panelsFor("agent", "header", fleetAgent).map((p) => p.id)).not.toContain(SEAL_PANEL);
    expect(panelsFor("agent", "header", null).map((p) => p.id)).not.toContain(SEAL_PANEL);
    expect(panelFits(SEAL_PANEL, "agent", sealedAgent)).toBe(true);
    expect(panelFits(SEAL_PANEL, "agent", fleetAgent)).toBe(false);
    // A sealed place has no workspace and no browser: only its seal is offered.
    expect(panelsFor("agent", "header", sealedAgent).map((p) => p.id)).toEqual([SEAL_PANEL]);
    expect(panelsFor("agent", "header", fleetAgent).map((p) => p.id)).toEqual(["diff", "browser"]);

    const { unmount } = wrap(<HeaderPanelButtons active={null} onToggle={vi.fn()} agent={fleetAgent} />);
    expect(screen.queryByTestId("header-panel-seal")).not.toBeInTheDocument();
    unmount();
    wrap(<HeaderPanelButtons active={null} onToggle={vi.fn()} agent={sealedAgent} />);
    expect(screen.getByTestId("header-panel-seal")).toBeInTheDocument();
  });

  it("the phone sheet shows 'Sealed · may read …' and opens the panel", async () => {
    const onOpenPanel = vi.fn();
    const user = userEvent.setup();
    wrap(
      <ChatOptionsSheet
        open
        onClose={vi.fn()}
        centerView="chat"
        onCenterViewChange={vi.fn()}
        canChat
        headlessChat
        detailLevel="normal"
        onDetailLevelChange={vi.fn()}
        onOpenPanel={onOpenPanel}
        agent={sealedAgent}
      />,
    );
    const row = screen.getByTestId("sheet-panel-seal");
    expect(within(row).getByText("Sealed")).toBeInTheDocument();
    expect(await within(row).findByTestId("seal-summary")).toHaveTextContent(
      "May read tasks, projects, deliverables, agents, machines and extensions",
    );
    await user.click(row);
    expect(onOpenPanel).toHaveBeenCalledWith(SEAL_PANEL);
  });
});

describe("SealPanel", () => {
  it("says what the place may do, its model and thinking, and offers no switch", async () => {
    roleMock.role = "operator";
    wrap(<SealPanel agentId="a1" agentName="Hand" />);
    expect(await screen.findByTestId("seal-state")).toHaveTextContent("Seal check passed");
    expect(screen.getByTestId("seal-may-read")).toHaveTextContent(
      "May read tasks, projects, deliverables, agents, machines and extensions",
    );
    expect(screen.getByText("May keep its own chats.")).toBeInTheDocument();
    expect(screen.getByText("qwen-local")).toBeInTheDocument();
    expect(screen.getByText("Off")).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
    expect(screen.queryByRole("radio")).not.toBeInTheDocument();
    // Not an admin: no way out offered.
    expect(screen.queryByTestId("seal-unseal")).not.toBeInTheDocument();
  });

  it("a failed seal check names its case", async () => {
    apiMock.agents.seal.mockResolvedValue({ ...SEAL, state: "stopped", case: "interfaces" });
    wrap(<SealPanel agentId="a1" agentName="Hand" />);
    expect(await screen.findByTestId("seal-case")).toHaveTextContent("network interface");
  });

  it("unseal is admin-only, explained, and only sent after the confirmation", async () => {
    const user = userEvent.setup();
    wrap(<SealPanel agentId="a1" agentName="Hand" />);
    await user.click(await screen.findByTestId("seal-unseal"));
    const body = await screen.findByTestId("seal-unseal-body");
    expect(body).toHaveTextContent("access to MC are removed");
    expect(body).toHaveTextContent("ordinary place");
    expect(body).toHaveTextContent("chats stay");
    expect(body).toHaveTextContent("cannot be sealed again");
    expect(apiMock.agents.unseal).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Unseal" }));
    await waitFor(() => expect(apiMock.agents.unseal).toHaveBeenCalledWith("a1"));
  });

  it("cancel sends nothing", async () => {
    const user = userEvent.setup();
    wrap(<SealPanel agentId="a1" agentName="Hand" />);
    await user.click(await screen.findByTestId("seal-unseal"));
    await screen.findByTestId("seal-unseal-body");
    // The dialog has two ways out (the X and Cancel); either sends nothing.
    await user.click(screen.getAllByRole("button", { name: "Cancel" }).at(-1)!);
    await waitFor(() => expect(screen.queryByTestId("seal-unseal-body")).not.toBeInTheDocument());
    expect(apiMock.agents.unseal).not.toHaveBeenCalled();
  });
});

describe("the composer says why a sealed chat has no thinking level", () => {
  it("names the seal, not a missing terminal", () => {
    const caps = { effortLevels: [], canSwitchEffort: false, effort: null, effortShared: false,
      effortReason: "sealed_place", effortModel: null, effortHarness: null };
    expect(effortReasonText(caps as never, null, (k) => k)).toBe("effortLockedSealed");
    expect(en.sessions.effortLockedSealed).toMatch(/seal/i);
    expect(de.sessions.effortLockedSealed).toMatch(/Siegel/);
  });
});

describe("seal words exist in both languages", () => {
  it("every capability key and every seal string is in EN and DE", () => {
    const keys = ["tasks", "projects", "deliverables", "agents", "boxes", "extensions"] as const;
    for (const cat of [en, de] as const) {
      const seal = (cat as { sessions: { seal: { read: Record<string, string> } & Record<string, unknown> } }).sessions.seal;
      for (const k of keys) expect(seal.read[k]).toBeTruthy();
      expect(Object.keys(seal).sort()).toEqual(Object.keys(en.sessions.seal).sort());
    }
    expect(de.sessions.panels.seal).toBe("Versiegelt");
  });
});
