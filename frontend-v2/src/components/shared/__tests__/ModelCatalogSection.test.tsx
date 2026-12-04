/**
 * ModelCatalogSection — vitest.
 *
 * Coverage:
 *   1. Rendern mit Modellen (Anbieter-Gruppe + Modell-IDs)
 *   2. „neu"-Badge NUR bei bound=false; gebundene Modelle bleiben ruhig
 *   3. new_count als Zähler in der Gruppenkopfzeile
 *   4. „Als Runtime anlegen" → Bestätigung → api.modelCatalog.bind(key, id)
 *   5. Status ok            → kein Hinweisband
 *   6. Status manifest_fallback → Fallback-Hinweis + reason
 *   7. Status credential_missing → Zugangsdaten-Erklärung, nicht als leer getarnt
 *   8. Status unreachable   → „Runtime offline", NICHT „keine Modelle"
 *   9. Leerer Katalog       → expliziter Leerzustand
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ModelCatalogSection } from "../ModelCatalogSection";
import { api } from "@/lib/api";
import type {
  ModelCatalogModel,
  ModelCatalogProvider,
  ModelCatalogResponse,
} from "@/lib/types";

const mkModel = (
  id: string,
  bound = false,
  extra: Partial<ModelCatalogModel> = {},
): ModelCatalogModel => ({ id, display_name: null, bound, ...extra });

const mkProvider = (
  overrides: Partial<ModelCatalogProvider> = {},
): ModelCatalogProvider => {
  const models = overrides.models ?? [
    mkModel("claude-opus-5"),
    mkModel("claude-opus-4-8", true),
  ];
  return {
    key: "anthropic",
    protocol: "anthropic",
    display_name: "Anthropic",
    endpoint: "https://api.anthropic.com",
    status: "ok",
    reason: null,
    cached_at: new Date().toISOString(),
    new_count: models.filter((m) => !m.bound).length,
    ...overrides,
    models,
  };
};

const mkList = (providers: ModelCatalogProvider[]): ModelCatalogResponse => ({ providers });

function renderSection() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ModelCatalogSection />
    </QueryClientProvider>,
  );
}

describe("ModelCatalogSection", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("renders the provider group with its models", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(mkList([mkProvider()]));
    renderSection();

    await waitFor(() => expect(screen.getByText("Anthropic")).toBeInTheDocument());
    expect(screen.getByText("claude-opus-5")).toBeInTheDocument();
    expect(screen.getByText("claude-opus-4-8")).toBeInTheDocument();
  });

  it("marks only unbound models as new and keeps bound models quiet", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(mkList([mkProvider()]));
    renderSection();

    await waitFor(() => expect(screen.getByText("claude-opus-5")).toBeInTheDocument());

    const rows = screen.getAllByTestId("catalog-model-row");
    const newRow = rows.find((r) => r.dataset.bound === "false")!;
    const boundRow = rows.find((r) => r.dataset.bound === "true")!;

    expect(within(newRow).getByTestId("catalog-new-badge")).toHaveTextContent("new");
    expect(within(newRow).getByRole("button", { name: /Create as runtime/ })).toBeInTheDocument();

    expect(within(boundRow).queryByTestId("catalog-new-badge")).not.toBeInTheDocument();
    expect(within(boundRow).queryByRole("button", { name: /Create as runtime/ })).not.toBeInTheDocument();
    expect(within(boundRow).getByText("bound")).toBeInTheDocument();
  });

  it("shows the new_count badge in the group header", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          models: [mkModel("a"), mkModel("b"), mkModel("c", true)],
          new_count: 2,
        }),
      ]),
    );
    renderSection();

    await waitFor(() =>
      expect(screen.getByTestId("catalog-new-count")).toHaveTextContent("2 new"),
    );
  });

  it("calls api.modelCatalog.bind after confirming 'Create as runtime'", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(mkList([mkProvider()]));
    const bindSpy = vi
      .spyOn(api.modelCatalog, "bind")
      .mockResolvedValue({ created: true, slug: "claude-opus-5" });

    renderSection();

    const btn = await screen.findByRole("button", { name: /Create as runtime/ });
    await userEvent.click(btn);

    // B2-ConfirmDialog statt window.confirm
    await waitFor(() => expect(screen.getByRole("dialog")).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: /^Create$/ }));

    await waitFor(() =>
      expect(bindSpy).toHaveBeenCalledWith("anthropic", "claude-opus-5"),
    );
  });

  it("status ok: no honesty banner", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(mkList([mkProvider()]));
    renderSection();

    await waitFor(() => expect(screen.getByText("Anthropic")).toBeInTheDocument());
    expect(screen.queryByTestId("catalog-status-banner")).not.toBeInTheDocument();
  });

  it("status manifest_fallback: says the live probe failed and shows the reason", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          status: "manifest_fallback",
          reason: "HTTP 500 from /v1/models",
        }),
      ]),
    );
    renderSection();

    const banner = await screen.findByTestId("catalog-status-banner");
    expect(banner).toHaveTextContent(/Live query failed/);
    expect(banner).toHaveTextContent(/known list/);
    expect(screen.getByTestId("catalog-status-reason")).toHaveTextContent(
      "HTTP 500 from /v1/models",
    );
  });

  it("status credential_missing: explains the credentials, does not fake an empty list", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          key: "grok",
          protocol: "grok",
          display_name: "Grok",
          status: "credential_missing",
          reason: "auth.json not mounted into the container",
          models: [],
          new_count: 0,
        }),
      ]),
    );
    renderSection();

    const banner = await screen.findByTestId("catalog-status-banner");
    expect(banner).toHaveTextContent(/credentials/i);
    expect(banner).toHaveTextContent(/not reachable/);
    expect(screen.getByTestId("catalog-status-reason")).toHaveTextContent(
      "auth.json not mounted into the container",
    );
    // No "no models" claim, even though the list is empty
    expect(screen.queryByText(/currently reports no models/)).not.toBeInTheDocument();
  });

  it("status unreachable: says 'Runtime offline', never 'keine Modelle'", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          key: "openai:qwen-general",
          protocol: "openai",
          display_name: "qwen-general",
          status: "unreachable",
          reason: "connection refused: 198.51.100.7:8000",
          models: [],
          new_count: 0,
        }),
      ]),
    );
    renderSection();

    const banner = await screen.findByTestId("catalog-status-banner");
    expect(banner).toHaveTextContent(/Runtime offline/);
    expect(screen.queryByText(/currently reports no models/)).not.toBeInTheDocument();
    expect(screen.getByTestId("catalog-provider")).toHaveAttribute("data-status", "unreachable");
  });

  // Round-3 user test (t4 S3): a box the runtime watcher already knows is
  // dark is not probed (the tab waited 30.7 s for two sleeping providers).
  // It says so in plain words — calm, not an error, and not "no models".
  it("status asleep: says the box is asleep or off, calmly, and how to ask anyway", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          key: "openai:sleepy-box",
          protocol: "openai",
          display_name: undefined as unknown as string,
          label: "Sleepy Box",
          status: "asleep",
          reason: null,
          models: [],
          new_count: 0,
        }),
      ]),
    );
    renderSection();

    const banner = await screen.findByTestId("catalog-status-banner");
    expect(banner).toHaveTextContent(/asleep or off/);
    expect(banner).toHaveTextContent(/Refetch/);
    expect(banner).not.toHaveTextContent(/Runtime offline/);
    expect(screen.getByTestId("catalog-provider")).toHaveAttribute("data-status", "asleep");
    // The provider's own name, not its internal key "openai:sleepy-box".
    expect(screen.getByText("Sleepy Box")).toBeInTheDocument();
    expect(screen.queryByText("openai:sleepy-box")).not.toBeInTheDocument();
    // Nothing to list, nothing to unfold: the group stays closed.
    expect(screen.queryByText(/No list available/)).not.toBeInTheDocument();
  });

  // Round-4 user test (t3 S1, r2 S1): an awake box whose model port is dark
  // read "asleep or off" while the Fleet tab said "free · ready".
  it("status no_model: says the box is awake and runs no model — not asleep", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          key: "openai:wake-box",
          protocol: "openai",
          display_name: undefined as unknown as string,
          label: "Wake Box",
          status: "no_model" as ModelCatalogProvider["status"],
          reason: "no_model",
          cached_at: null,
          models: [],
          new_count: 0,
        }),
      ]),
    );
    renderSection();

    const banner = await screen.findByTestId("catalog-status-banner");
    expect(banner).toHaveTextContent(/awake/);
    expect(banner).toHaveTextContent(/no model/);
    expect(banner).not.toHaveTextContent(/asleep/);
    expect(screen.getByTestId("catalog-provider")).toHaveAttribute("data-status", "no_model");
    expect(screen.getByTestId("catalog-provider-row")).toHaveTextContent(/awake · no model/);
    // The code itself never shows (it is the status, said once in words).
    expect(screen.queryByTestId("catalog-status-reason")).not.toBeInTheDocument();
  });

  // t3 NICE-3 / r2 S1: raw codes under the sentence, and "checked < 1 min
  // ago" next to "not queried".
  it("never shows a raw status code and no check time for a box it did not ask", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          key: "openai:sleepy-box", protocol: "openai", label: "Sleepy Box",
          status: "asleep", reason: "asleep", cached_at: null, models: [], new_count: 0,
        }),
        mkProvider({
          key: "grok", protocol: "grok", display_name: "Grok",
          status: "credential_missing", reason: "credential_missing", models: [], new_count: 0,
        }),
      ]),
    );
    renderSection();

    await screen.findAllByTestId("catalog-status-banner");
    const page = document.body.textContent ?? "";
    expect(page).not.toMatch(/\basleep\b(?! or off)/);
    expect(page).not.toContain("credential_missing");
    const sleepy = screen.getAllByTestId("catalog-provider").find((el) => el.getAttribute("data-provider") === "openai:sleepy-box")!;
    expect(within(sleepy).queryByText(/^checked/)).not.toBeInTheDocument();
  });

  it("says a reason code in words: the kimi list came from its config because the credential is gone", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          key: "kimi", protocol: "kimi", display_name: "Kimi Code",
          status: "cli_config", reason: "credential_missing", models: [mkModel("k3")], new_count: 1,
        }),
      ]),
    );
    renderSection();

    const reason = await screen.findByTestId("catalog-status-reason");
    expect(reason).toHaveTextContent(/credentials are missing or were rejected/);
    expect(document.body.textContent).not.toContain("credential_missing");
  });

  // PR #964 review: the slot name "<box> :8000 (aktuell: <model>)" repeated the
  // model that is listed right below it, and was cut on the phone.
  it("drops the slot's '(aktuell: …)' suffix while the models are listed", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          key: "openai:slot-box",
          protocol: "openai",
          display_name: undefined as unknown as string,
          label: "Slot Box :8000 (aktuell: Some-Model-1017)",
          models: [mkModel("Some-Model-1017", true)],
          new_count: 0,
        }),
      ]),
    );
    renderSection();

    expect(await screen.findByText("Slot Box :8000")).toBeInTheDocument();
    expect(screen.queryByText(/aktuell:/)).not.toBeInTheDocument();
  });

  it("drops the word-free slot suffix (' · <model>') while the models are listed", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          key: "openai:slot-box",
          protocol: "openai",
          display_name: undefined as unknown as string,
          label: "Slot Box :8000 · Some-Model-1017",
          models: [mkModel("Some-Model-1017", true)],
          new_count: 0,
        }),
      ]),
    );
    renderSection();

    expect(await screen.findByText("Slot Box :8000")).toBeInTheDocument();
  });

  // PR #971 review: "kein Modell" three times in one block — slot suffix,
  // status label and banner. For no_model the suffix goes too.
  it("drops the slot's '(aktuell: kein Modell)' suffix for an awake box without a model", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          key: "openai:slot-box",
          protocol: "openai",
          display_name: undefined as unknown as string,
          label: "Slot Box :8000 (aktuell: kein Modell)",
          status: "no_model" as ModelCatalogProvider["status"],
          reason: "no_model",
          cached_at: null,
          models: [],
          new_count: 0,
        }),
      ]),
    );
    renderSection();

    expect(await screen.findByText("Slot Box :8000")).toBeInTheDocument();
    expect(screen.queryByText(/aktuell:/)).not.toBeInTheDocument();
  });

  // PR #971 review: the fallback for an unknown code had no test of its own —
  // every code the "never raw" test used is mapped. Free text still shows.
  it("hides an unknown reason code but keeps a free-text reason", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          key: "grok", protocol: "grok", display_name: "Grok",
          status: "unreachable", reason: "some_future_code", models: [], new_count: 0,
        }),
        mkProvider({
          key: "kimi", protocol: "kimi", display_name: "Kimi Code",
          status: "unreachable", reason: "HTTP 502 from upstream", models: [], new_count: 0,
        }),
      ]),
    );
    renderSection();

    await screen.findAllByTestId("catalog-status-banner");
    expect(document.body.textContent).not.toContain("some_future_code");
    const reasons = screen.getAllByTestId("catalog-status-reason");
    expect(reasons).toHaveLength(1);
    expect(reasons[0]).toHaveTextContent("HTTP 502 from upstream");
  });

  it("status cli_config: names the CLI config as the source, not 'live' and not 'Manifest'", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          key: "kimi",
          protocol: "kimi",
          display_name: "Kimi Code",
          status: "cli_config",
          reason: "credential_missing",
          models: [mkModel("k3", false, { display_name: "K3", context_window: 1048576 })],
          new_count: 1,
        }),
      ]),
    );
    renderSection();

    const banner = await screen.findByTestId("catalog-status-banner");
    expect(banner).toHaveTextContent(/CLI's own config/);
    // Must NOT present itself as a confirmed live query …
    expect(banner).toHaveTextContent(/not confirmed by the provider/);
    // … and not be maligned as a stale hand manifest.
    expect(banner).not.toHaveTextContent(/known list/);
    expect(screen.getByTestId("catalog-provider")).toHaveAttribute(
      "data-status",
      "cli_config",
    );
    // Models are genuinely present — the empty state must not kick in.
    expect(screen.getByText("k3")).toBeInTheDocument();
    expect(screen.queryByText(/currently reports no models/)).not.toBeInTheDocument();
  });

  it("cli_only model: shown, explained, and NOT offered as bindable", async () => {
    const bind = vi.spyOn(api.modelCatalog, "bind");
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(
      mkList([
        mkProvider({
          key: "grok",
          protocol: "grok",
          display_name: "Grok (CLI-Proxy)",
          status: "ok",
          models: [
            mkModel("grok-4.5", true),
            mkModel("composer-2.5-fast", false, {
              cli_only: true,
              note: "Vom Endpoint abgelehnt (HTTP 400).",
            }),
          ],
          new_count: 0,
        }),
      ]),
    );
    renderSection();

    // Group stays closed: cli_only doesn't count as "new", so there's
    // nothing here that would need the page to auto-expand.
    const header = await screen.findByRole("button", { name: /Grok \(CLI-Proxy\)/ });
    expect(screen.queryByTestId("catalog-new-count")).not.toBeInTheDocument();
    await userEvent.click(header);

    // Visible once expanded — the operator should know the model exists.
    await waitFor(() => expect(screen.getByText("composer-2.5-fast")).toBeInTheDocument());
    const badge = screen.getByTestId("catalog-cli-only-badge");
    expect(badge).toHaveTextContent(/CLI only/);
    expect(badge).toHaveAttribute("title", "Vom Endpoint abgelehnt (HTTP 400).");

    // But neither advertised as "new" nor creatable — an option that would
    // then fail is worse than not offering one at all.
    expect(screen.queryByTestId("catalog-new-badge")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Create as runtime/ }),
    ).not.toBeInTheDocument();
    expect(bind).not.toHaveBeenCalled();
  });

  it("renders an explicit empty state when no providers are configured", async () => {
    vi.spyOn(api.modelCatalog, "list").mockResolvedValue(mkList([]));
    renderSection();

    await waitFor(() =>
      expect(screen.getByText(/No providers configured/)).toBeInTheDocument(),
    );
  });

  it("renders an error state when the catalog cannot be loaded", async () => {
    vi.spyOn(api.modelCatalog, "list").mockRejectedValue(new Error("API 500: boom"));
    renderSection();

    await waitFor(() =>
      expect(screen.getByText(/could not be loaded/)).toBeInTheDocument(),
    );
  });
});
