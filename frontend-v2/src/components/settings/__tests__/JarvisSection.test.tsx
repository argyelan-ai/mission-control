/**
 * Settings › Jarvis (ADR-115 PR 2) with the REAL next-intl and catalogs, in
 * English and German: one "Read" switch per area that has read tools, chat
 * text as its own switch (off by default), the other areas named once, and
 * every tap saved at once through the one route that writes the switches.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";
import type { JarvisView } from "@/lib/api";

vi.unmock("next-intl");
vi.setConfig({ testTimeout: 15_000 });

const m = vi.hoisted(() => ({ jarvis: vi.fn(), jarvisSwitches: vi.fn(), error: vi.fn() }));
vi.mock("@/lib/api", () => ({
  api: { voiceLive: { jarvis: m.jarvis, jarvisSwitches: m.jarvisSwitches } },
}));
vi.mock("@/lib/notify", () => ({ notify: { success: vi.fn(), error: m.error, warning: vi.fn(), info: vi.fn() } }));

const { NextIntlClientProvider } = await import("next-intl");
const { JarvisSection } = await import("../JarvisSection");

function view(over: Partial<JarvisView> = {}): JarvisView {
  return {
    name: "Helper",
    persona_version: "j1",
    areas: [
      { id: "tasks", read: true, available: true },
      { id: "agents_chats", read: true, available: true },
      { id: "models_devices", read: true, available: true },
      { id: "approvals", read: true, available: false },
      { id: "notes_knowledge", read: true, available: false },
      { id: "schedules_loops", read: true, available: false },
    ],
    chat_text: false,
    ...over,
  };
}

function renderIn(locale: "en" | "de") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en}>
      <QueryClientProvider client={qc}>
        <JarvisSection isAdmin />
      </QueryClientProvider>
    </NextIntlClientProvider>,
  );
}

type Tree = { [k: string]: string | Tree };
function leaves(tree: Tree, prefix = ""): string[] {
  return Object.entries(tree).flatMap(([k, v]) => (typeof v === "string" ? [prefix + k] : leaves(v, `${prefix}${k}.`)));
}

beforeEach(() => {
  m.jarvis.mockReset();
  m.jarvisSwitches.mockReset();
  m.error.mockReset();
});

describe("Settings › Jarvis", () => {
  it("German and English have the same keys", () => {
    const pick = (c: unknown) => (c as { settings: { jarvis: Tree } }).settings.jarvis;
    expect(leaves(pick(de)).sort()).toEqual(leaves(pick(en)).sort());
  });

  it("shows a Read switch per available area, chat text off, the rest named once (EN)", async () => {
    m.jarvis.mockResolvedValue(view());
    renderIn("en");
    expect(await screen.findByRole("switch", { name: "Tasks" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("switch", { name: "Agents & chats" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("switch", { name: "Models & devices" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("switch", { name: "Chat text" })).toHaveAttribute("aria-checked", "false");
    expect(screen.queryByRole("switch", { name: "Approvals" })).toBeNull();
    expect(screen.getByTestId("jarvis-later-areas")).toHaveTextContent(
      "Approvals, Notes & knowledge, Schedules & loops: comes in a later update.",
    );
    expect(screen.getByText("Read")).toBeInTheDocument();
    expect(screen.getAllByRole("switch")).toHaveLength(4);
  });

  it("speaks German only in German", async () => {
    m.jarvis.mockResolvedValue(view());
    renderIn("de");
    expect(await screen.findByRole("switch", { name: "Aufgaben" })).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Chat-Texte" })).toBeInTheDocument();
    expect(screen.getByText("Lesen")).toBeInTheDocument();
    expect(screen.queryByText("Read")).toBeNull();
    expect(screen.queryByText(/Tasks|Chat text/)).toBeNull();
  });

  it("saves a tap at once and takes MC's answer", async () => {
    m.jarvis.mockResolvedValue(view());
    m.jarvisSwitches.mockResolvedValue(view({ areas: view().areas.map((a) => (a.id === "tasks" ? { ...a, read: false } : a)) }));
    renderIn("en");
    await userEvent.click(await screen.findByRole("switch", { name: "Tasks" }));
    expect(m.jarvisSwitches).toHaveBeenCalledWith({ tasks: false });
    await waitFor(() => expect(screen.getByRole("switch", { name: "Tasks" })).toHaveAttribute("aria-checked", "false"));
  });

  it("switching chat text on sends only that switch; MC switches its area on", async () => {
    m.jarvis.mockResolvedValue(view());
    m.jarvisSwitches.mockResolvedValue(view({ chat_text: true }));
    renderIn("en");
    await userEvent.click(await screen.findByRole("switch", { name: "Chat text" }));
    expect(m.jarvisSwitches).toHaveBeenCalledWith({ chat_text: true });
    await waitFor(() => expect(screen.getByRole("switch", { name: "Chat text" })).toHaveAttribute("aria-checked", "true"));
  });

  it("rolls back and says so when saving fails", async () => {
    m.jarvis.mockResolvedValue(view());
    m.jarvisSwitches.mockRejectedValue(new Error("API 500: x"));
    renderIn("en");
    await userEvent.click(await screen.findByRole("switch", { name: "Models & devices" }));
    await waitFor(() => expect(m.error).toHaveBeenCalledWith("Could not save the switch. Try again."));
    expect(screen.getByRole("switch", { name: "Models & devices" })).toHaveAttribute("aria-checked", "true");
  });

  it("renders nothing while MC has Jarvis off (404)", async () => {
    m.jarvis.mockRejectedValue(new Error("API 404: off"));
    const { container } = renderIn("en");
    await waitFor(() => expect(m.jarvis).toHaveBeenCalled());
    expect(container.querySelector("[data-testid='settings-jarvis']")).toBeNull();
  });
});
