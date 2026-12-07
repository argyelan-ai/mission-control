/**
 * HostRecipeSwitcher — pre-flight hints (recipe switcher P4).
 *
 * The backend computes the capacity completely (`capacity.warnings`); the
 * UI shows the sentences, it recalculates NOTHING. Covered:
 *   1. warnings appear as hint text under the entry in the list
 *   2. without warnings there is no hint text
 *   3. the warnings also appear in the confirm row — where the click happens
 *   4. a hard violation goes via `startable:false` + `reason` (as before),
 *      the warnings next to it do not disappear because of that
 *   5. an old backend without `capacity` breaks nothing
 *
 * Sabotage probe (run 05.09.): `capacityWarnings` set to `[]` →
 * 4 of 7 tests fail (helper, list, hard violation, confirm row).
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HostRecipeSwitcher, capacityWarnings } from "../HostRecipeSwitcher";
import { api } from "@/lib/api";
import type { HostRecipe } from "@/lib/types";

function makeRecipe(over: Partial<HostRecipe> & { slug: string }): HostRecipe {
  return {
    display_name: over.slug, engine: "vllm_docker", topology: { nodes: 1 }, port: 8000,
    instance_runtime_id: null, running: false, startable: true, fit: "solo", reason: null,
    busy_hosts: [], candidate_workers: [],
    ...over,
  };
}

const TIGHT = "Box 'box-a': only 20 GB free, start may fail on memory.";
const UNKNOWN = "Box 'box-b': capacity unknown (no telemetry).";
const TOO_SMALL = "Box 'box-a' has 60 GB, recipe needs 100 GB.";

const WARNED = makeRecipe({
  slug: "recipe-warned", display_name: "Recipe Warned",
  capacity: { ok: true, warnings: [TIGHT, UNKNOWN], boxes: [] },
});

const CLEAN = makeRecipe({
  slug: "recipe-clean", display_name: "Recipe Clean",
  capacity: { ok: true, warnings: [], boxes: [] },
});

const BLOCKED = makeRecipe({
  slug: "recipe-blocked", display_name: "Recipe Blocked",
  startable: false, reason: TOO_SMALL,
  capacity: { ok: false, warnings: [UNKNOWN], boxes: [] },
});

const LEGACY = makeRecipe({ slug: "recipe-legacy", display_name: "Recipe Legacy" });

const FIXTURE = [WARNED, CLEAN, BLOCKED, LEGACY];

function renderWithQuery(ui: React.ReactElement) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

async function openList() {
  const trigger = await screen.findByTestId("recipe-dropdown-trigger");
  await act(async () => { trigger.click(); });
  return screen.findByTestId("recipe-dropdown-list");
}

describe("capacityWarnings", () => {
  it("passes the backend's sentences through unchanged", () => {
    expect(capacityWarnings(WARNED)).toEqual([TIGHT, UNKNOWN]);
  });

  it("is empty when the backend does not send the field", () => {
    expect(capacityWarnings(LEGACY)).toEqual([]);
  });
});

describe("HostRecipeSwitcher — Vorflug-Hinweise", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(api.hosts, "recipes").mockResolvedValue(FIXTURE as never);
  });

  it("shows the warnings under the entry", async () => {
    renderWithQuery(<HostRecipeSwitcher hostId="id-box-a" />);
    await openList();

    const hint = screen.getByTestId("recipe-capacity-recipe-warned");
    expect(hint.textContent).toContain(TIGHT);
    expect(hint.textContent).toContain(UNKNOWN);
  });

  it("shows no hint without warnings — and none with an old backend", async () => {
    renderWithQuery(<HostRecipeSwitcher hostId="id-box-a" />);
    await openList();

    expect(screen.queryByTestId("recipe-capacity-recipe-clean")).toBeNull();
    expect(screen.queryByTestId("recipe-capacity-recipe-legacy")).toBeNull();
  });

  it("shows both the reason AND the warning on a hard violation", async () => {
    renderWithQuery(<HostRecipeSwitcher hostId="id-box-a" />);
    await openList();

    expect(screen.getByTestId("recipe-reason-recipe-blocked").textContent).toBe(TOO_SMALL);
    expect(screen.getByTestId("recipe-capacity-recipe-blocked").textContent).toContain(UNKNOWN);
    expect(screen.getByTestId("recipe-option-recipe-blocked")).toBeDisabled();
  });

  it("repeats the warnings in the confirm row", async () => {
    renderWithQuery(<HostRecipeSwitcher hostId="id-box-a" />);
    await openList();
    await act(async () => { screen.getByTestId("recipe-option-recipe-warned").click(); });

    const hint = await screen.findByTestId("recipe-confirm-capacity");
    expect(hint.textContent).toContain(TIGHT);
    expect(hint.textContent).toContain(UNKNOWN);
    // Warned is not locked — the button stays clickable.
    expect(screen.getByTestId("recipe-confirm-start")).not.toBeDisabled();
  });

  it("shows nothing in the confirm row when there is nothing to warn about", async () => {
    renderWithQuery(<HostRecipeSwitcher hostId="id-box-a" />);
    await openList();
    await act(async () => { screen.getByTestId("recipe-option-recipe-clean").click(); });

    await screen.findByTestId("recipe-confirm");
    expect(screen.queryByTestId("recipe-confirm-capacity")).toBeNull();
  });
});
