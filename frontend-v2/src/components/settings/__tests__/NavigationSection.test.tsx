/**
 * Settings › Navigation (ADR-107 §5, PR C2).
 * Sabotage probes: drop `canPlace` in the options (→ "Inbox has no Hidden" /
 * "seventh entry" red); render a picker for Chat (→ "Chat" red); make Reset
 * write the current layout (→ "Reset" red); drop the D20 landing group
 * (→ "Memory and Skills" red).
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const api = vi.hoisted(() => ({ stored: null as unknown, get: vi.fn(), set: vi.fn() }));
vi.mock("@/lib/api", () => ({ api: { settings: { get: api.get, set: api.set } } }));

import { NavigationSection } from "../NavigationSection";
import { useAppStore } from "@/lib/store";
import { DEFAULT_LAYOUT, MAIN_MAX } from "@/lib/navLayout";

function renderSection() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <NavigationSection isAdmin />
    </QueryClientProvider>,
  );
}
const rowsOf = (group: string) =>
  [...screen.getByTestId(`nav-group-${group}`).querySelectorAll("[data-testid^='nav-row-']")].map((r) =>
    r.getAttribute("data-testid")!.replace("nav-row-", ""),
  );
const optionsOf = (id: string) =>
  [...(screen.getByTestId(`nav-place-${id}`) as HTMLSelectElement).options].map((o) => [o.value, o.disabled]);
const lastSaved = () => api.set.mock.calls.at(-1)?.[1];

beforeEach(() => {
  localStorage.clear();
  api.stored = null;
  api.get.mockReset().mockImplementation(async () => {
    if (api.stored === null) throw new Error("API 404: Setting not found");
    return { key: "nav.layout", value: api.stored };
  });
  api.set.mockReset().mockImplementation(async (key: string, value: unknown) => {
    api.stored = value;
    return { key, value };
  });
  useAppStore.setState({ currentUser: { id: "u1", email: "u@example.test", name: "U", role: "admin" } });
});

describe("Settings › Navigation", () => {
  it("default: Chat · Models · Knowledge in the navigation, Memory and Skills on the Knowledge page, Benchmark hidden, the rest under More", async () => {
    renderSection();
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    expect(rowsOf("main")).toEqual(["chat", "models", "knowledge"]);
    expect(rowsOf("landing-knowledge").sort()).toEqual(["memory", "skills"]);
    expect(rowsOf("more")).toContain("agents");
    // In no menu by default (operator decision 25.12.2026), but placeable here.
    expect(rowsOf("off")).toEqual(["bench"]);
    expect(screen.getByRole("heading", { name: "On the Knowledge page" })).toBeInTheDocument();
    // One name per page (D18): the menu name.
    expect(within(screen.getByTestId("nav-row-models")).getByText("Models")).toBeInTheDocument();
  });

  it("Chat has no picker and says it is always shown", () => {
    renderSection();
    expect(screen.queryByTestId("nav-place-chat")).toBeNull();
    expect(within(screen.getByTestId("nav-row-chat")).getByText("Always shown")).toBeInTheDocument();
  });

  it("Inbox offers no 'Hidden'; an ordinary page does", () => {
    renderSection();
    expect(optionsOf("inbox").map(([v]) => v)).toEqual(["main", "more"]);
    expect(optionsOf("agents").map(([v]) => v)).toEqual(["main", "more", "off"]);
    expect(within(screen.getByTestId("nav-row-inbox")).getByText("Your approvals arrive here")).toBeInTheDocument();
  });

  it("a landing page offers two choices while its parent is in the navigation, three when not", async () => {
    renderSection();
    expect(optionsOf("memory").map(([v]) => v)).toEqual(["main", "more"]);
    fireEvent.change(screen.getByTestId("nav-place-knowledge"), { target: { value: "more" } });
    await waitFor(() => expect(rowsOf("more")).toContain("memory"));
    expect(screen.queryByTestId("nav-group-landing-knowledge")).toBeNull();
    expect(optionsOf("memory").map(([v]) => v)).toEqual(["main", "more", "off"]);
  });

  it("changing a picker moves the row and saves the whole layout", async () => {
    renderSection();
    fireEvent.change(screen.getByTestId("nav-place-agents"), { target: { value: "main" } });
    await waitFor(() => expect(rowsOf("main")).toEqual(["chat", "models", "knowledge", "agents"]));
    await waitFor(() => expect(api.set).toHaveBeenCalled());
    expect(api.set.mock.calls[0][0]).toBe("nav.layout");
    expect(lastSaved().main).toEqual(["chat", "models", "knowledge", "agents"]);
    fireEvent.change(screen.getByTestId("nav-place-insights"), { target: { value: "off" } });
    await waitFor(() => expect(rowsOf("off")).toEqual(["bench", "insights"]));
  });

  it(`when ${MAIN_MAX} entries stand in the navigation, 'Navigation' is disabled elsewhere and one line says why`, async () => {
    api.stored = { v: 1, main: ["chat", "models", "knowledge", "agents", "inbox", "files"], more: [], off: [] };
    renderSection();
    await waitFor(() => expect(rowsOf("main")).toHaveLength(MAIN_MAX));
    expect(optionsOf("tasks")).toContainEqual(["main", true]);
    expect(screen.getByTestId("nav-group-main-note")).toHaveTextContent(`At most ${MAIN_MAX} entries`);
  });

  it("phone ↑ / ↓ move a row; the first row cannot go up, the last not down", async () => {
    renderSection();
    expect(screen.getByTestId("nav-up-chat")).toBeDisabled();
    expect(screen.getByTestId("nav-down-knowledge")).toBeDisabled();
    fireEvent.click(screen.getByTestId("nav-up-models"));
    await waitFor(() => expect(rowsOf("main")).toEqual(["models", "chat", "knowledge"]));
    expect(lastSaved().main).toEqual(["models", "chat", "knowledge"]);
    expect(screen.getByRole("status")).toHaveTextContent("Models: place 1 of 3");
  });

  it("desktop grip: ArrowDown on the focused handle moves the row (keyboard path)", async () => {
    renderSection();
    const grip = screen.getByTestId("nav-grip-chat");
    expect(grip).toHaveAccessibleName("Move Chat: drag, or use the arrow keys");
    fireEvent.keyDown(grip, { key: "ArrowDown" });
    await waitFor(() => expect(rowsOf("main")).toEqual(["models", "chat", "knowledge"]));
  });

  it("Reset asks once, then writes the empty layout (= the default)", async () => {
    api.stored = { v: 1, main: ["knowledge", "chat"], more: [], off: ["insights"] };
    renderSection();
    await waitFor(() => expect(rowsOf("main")).toEqual(["knowledge", "chat", "models"]));
    fireEvent.click(screen.getByTestId("nav-reset"));
    const dialog = await screen.findByText("Reset the navigation?");
    // Portal rule: the dialog lives in document.body, not in the section.
    expect(screen.getByTestId("settings-navigation").contains(dialog)).toBe(false);
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Reset" }));
    await waitFor(() => expect(lastSaved()).toEqual(DEFAULT_LAYOUT));
    await waitFor(() => expect(rowsOf("main")).toEqual(["chat", "models", "knowledge"]));
    expect(rowsOf("off")).toEqual(["bench"]);
  });
});
