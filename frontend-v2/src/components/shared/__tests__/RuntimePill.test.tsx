/**
 * RuntimePill — Phase 15 T3.6 vitest.
 *
 * Coverage:
 *   1. compact variant renders display_name once runtime data resolves
 *   2. host agent without runtime_id shows the muted scope chip
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RuntimePill } from "../RuntimePill";
import { api } from "@/lib/api";
import type { Agent } from "@/lib/types";
import { C } from "@/lib/colors";

function renderWithQuery(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

const mkAgent = (overrides: Partial<Agent> = {}): Agent =>
  ({
    id: "a",
    name: "Davinci",
    agent_runtime: "cli-bridge",
    runtime_id: "rt-1",
    status: "online",
    is_board_lead: false,
    context_tokens: 0,
    context_max: 200_000,
    ...overrides,
  }) as Agent;

describe("RuntimePill", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("renders the display_name once runtime data resolves (compact)", async () => {
    vi.spyOn(api.runtimes, "listRows").mockResolvedValue({
      runtimes: [
        {
          id: "rt-1",
          slug: "qwen-general",
          display_name: "Qwen 3.6",
          runtime_type: "vllm_docker",
          endpoint: "http://x/v1",
          enabled: true,
        } as never,
      ],
    } as never);
    renderWithQuery(<RuntimePill agent={mkAgent()} variant="compact" />);
    await waitFor(() => expect(screen.getByText("Qwen 3.6")).toBeInTheDocument());
  });

  // Round-2 user test (t4 S-neu-1): the pill used to wait for the live-probed
  // list (5.1 s, held up by one sleeping box) and said "no runtime" in
  // English the whole time. It now reads the unprobed rows (DB only, ms) and
  // shows a neutral placeholder while they load.
  it("reads the unprobed rows, never the live-probed list", async () => {
    const probed = vi.spyOn(api.runtimes, "list").mockRejectedValue(new Error("must not be used"));
    vi.spyOn(api.runtimes, "listRows").mockResolvedValue({
      runtimes: [
        { id: "rt-1", slug: "s", display_name: "Spark Slot", runtime_type: "openai_compatible",
          endpoint: "http://x/v1", enabled: true, max_context_len: 1_048_576,
          state: "unknown", container_status: "not_probed" } as never,
      ],
    } as never);
    renderWithQuery(<RuntimePill agent={mkAgent()} />);
    await waitFor(() => expect(screen.getByText("Spark Slot")).toBeInTheDocument());
    expect(screen.getByText((_, el) => el?.textContent === "· 1.0M")).toBeInTheDocument();
    expect(probed).not.toHaveBeenCalled();
  });

  // Round-3 (t3 NICE-5b): a slot row's name already carries the model
  // ("BOX-A :8000 (aktuell: <model>)") and the pill leads with the model —
  // it read "Model-X · BOX-A :8000 (aktuell: Model-X)", the model twice.
  it("names the model once for a slot row", async () => {
    vi.spyOn(api.runtimes, "listRows").mockResolvedValue({
      runtimes: [
        { id: "rt-1", slug: "box-a-slot", display_name: "BOX-A :8000 (aktuell: Model-X)",
          runtime_type: "openai_compatible", endpoint: "http://x/v1", enabled: true,
          model_identifier: "Model-X", is_slot: true, max_context_len: 1_048_576 } as never,
      ],
    } as never);
    const { container } = renderWithQuery(<RuntimePill agent={mkAgent()} />);
    await waitFor(() => expect(container).toHaveTextContent("BOX-A :8000"));
    expect(container.textContent?.match(/Model-X/g) ?? []).toHaveLength(1);
    expect(container).not.toHaveTextContent("aktuell");
  });

  // Language audit 2026-12-04: the backend now writes a word-free slot name
  // ("BOX-A :8000 · <model>"); the model is still named once.
  it("names the model once for a slot row with the word-free name", async () => {
    vi.spyOn(api.runtimes, "listRows").mockResolvedValue({
      runtimes: [
        { id: "rt-1", slug: "box-a-slot", display_name: "BOX-A :8000 · Model-X",
          runtime_type: "openai_compatible", endpoint: "http://x/v1", enabled: true,
          model_identifier: "Model-X", is_slot: true, max_context_len: 1_048_576 } as never,
      ],
    } as never);
    const { container } = renderWithQuery(<RuntimePill agent={mkAgent()} />);
    await waitFor(() => expect(container).toHaveTextContent("BOX-A :8000"));
    expect(container.textContent?.match(/Model-X/g) ?? []).toHaveLength(1);
  });

  it("shows a neutral placeholder while loading — never 'no runtime'", () => {
    vi.spyOn(api.runtimes, "listRows").mockImplementation(() => new Promise(() => {}));
    renderWithQuery(<RuntimePill agent={mkAgent()} />);
    expect(screen.getByTestId("runtime-pill-loading")).toHaveAttribute("aria-label", "Loading runtime…");
    expect(screen.queryByText(/no runtime/i)).not.toBeInTheDocument();
  });

  it("says 'no runtime' only once the rows are loaded and none matches — translated", async () => {
    vi.spyOn(api.runtimes, "listRows").mockResolvedValue({ runtimes: [] } as never);
    renderWithQuery(<RuntimePill agent={mkAgent()} />);
    expect(await screen.findByText("No runtime bound")).toBeInTheDocument();
  });

  it("says nothing when the rows cannot be read — never a false 'none'", async () => {
    const rows = vi.spyOn(api.runtimes, "listRows").mockRejectedValue(new Error("down"));
    const { container } = renderWithQuery(<RuntimePill agent={mkAgent()} />);
    await waitFor(() => expect(rows).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByTestId("runtime-pill-loading")).not.toBeInTheDocument());
    expect(container).toBeEmptyDOMElement();
  });

  it("renders host scope chip for host agents without runtime_id", () => {
    renderWithQuery(
      <RuntimePill
        agent={mkAgent({ agent_runtime: "host", runtime_id: null, model: "claude-opus-4-7" })}
        variant="compact"
      />,
    );
    expect(screen.getByText("host")).toBeInTheDocument();
    expect(screen.getByText("claude-opus-4-7")).toBeInTheDocument();
  });

  it("renders hermes runtime with its own dot colour (brightest neutral, not a second clay)", async () => {
    vi.spyOn(api.runtimes, "listRows").mockResolvedValue({
      runtimes: [
        {
          id: "rt-hermes",
          slug: "hermes-host",
          display_name: "Hermes",
          runtime_type: "hermes",
          endpoint: "host://hermes",
          enabled: true,
          single_instance: true,
        } as never,
      ],
    } as never);
    const { container } = renderWithQuery(
      <RuntimePill agent={mkAgent({ runtime_id: "rt-hermes" })} variant="default" />,
    );
    await waitFor(() => expect(screen.getByText("Hermes")).toBeInTheDocument());
    // the dot is the rounded span painted with the runtime-type colour
    const dot = Array.from(container.querySelectorAll("span.rounded-full")).find(
      (el) => (el as HTMLElement).style.backgroundColor === C.textPrimary,
    );
    expect(dot, "expected the hermes dot in C.textPrimary").toBeDefined();
    expect(dot).toBeTruthy();
  });

  it("renders the lock icon when runtime.single_instance === true", async () => {
    vi.spyOn(api.runtimes, "listRows").mockResolvedValue({
      runtimes: [
        {
          id: "rt-hermes",
          slug: "hermes-host",
          display_name: "Hermes",
          runtime_type: "hermes",
          endpoint: "host://hermes",
          enabled: true,
          single_instance: true,
        } as never,
      ],
    } as never);
    renderWithQuery(<RuntimePill agent={mkAgent({ runtime_id: "rt-hermes" })} variant="compact" />);
    await waitFor(() => expect(screen.getByTestId("runtime-lock-icon")).toBeInTheDocument());
  });

  it("does not render the lock icon when single_instance is false/undefined", async () => {
    vi.spyOn(api.runtimes, "listRows").mockResolvedValue({
      runtimes: [
        {
          id: "rt-1",
          slug: "qwen-general",
          display_name: "Qwen 3.6",
          runtime_type: "vllm_docker",
          endpoint: "http://x/v1",
          enabled: true,
        } as never,
      ],
    } as never);
    renderWithQuery(<RuntimePill agent={mkAgent()} variant="compact" />);
    await waitFor(() => expect(screen.getByText("Qwen 3.6")).toBeInTheDocument());
    expect(screen.queryByTestId("runtime-lock-icon")).toBeNull();
  });

  // ── PR9: the live model leads, the box name follows ──────────────────────
  //
  // Before 08.08. the default pill read "<display_name> · <model>". Mark saw
  // "Spark vLLM (Laguna/Qwen — switchable)" on an agent whose engine had long
  // since been switched to DeepSeek, because the box name is what the eye
  // reaches first and it says nothing about what is running.

  const SPARK_RT = {
    id: "rt-spark",
    slug: "qwen-general",
    display_name: "Spark vLLM (switchbar)",
    runtime_type: "vllm_docker",
    endpoint: "http://192.0.2.10:8000/v1",
    model_identifier: "deepseek-v4-flash-0731-spark",
    max_context_len: 262144,
    enabled: true,
  };

  it("puts the served model before the box name and shows the window", async () => {
    vi.spyOn(api.runtimes, "listRows").mockResolvedValue({
      runtimes: [SPARK_RT as never],
    } as never);
    renderWithQuery(<RuntimePill agent={mkAgent({ runtime_id: "rt-spark" })} />);

    const model = await screen.findByText("deepseek-v4-flash-0731-spark");
    const box = screen.getByText(/Spark vLLM \(switchbar\)/);
    expect(screen.getByText(/262k/)).toBeInTheDocument();
    // Document order, not just presence — which one is read first is the point.
    expect(model.compareDocumentPosition(box) & Node.DOCUMENT_POSITION_FOLLOWING)
      .toBeTruthy();
  });

  it("omits the window when the runtime has none", async () => {
    vi.spyOn(api.runtimes, "listRows").mockResolvedValue({
      runtimes: [{ ...SPARK_RT, max_context_len: 0 } as never],
    } as never);
    renderWithQuery(<RuntimePill agent={mkAgent({ runtime_id: "rt-spark" })} />);
    await screen.findByText("deepseek-v4-flash-0731-spark");
    expect(screen.queryByText(/ctx|262k|0k/)).toBeNull();
  });

  it("still names the box when no model is bound yet", async () => {
    vi.spyOn(api.runtimes, "listRows").mockResolvedValue({
      runtimes: [{ ...SPARK_RT, model_identifier: null } as never],
    } as never);
    renderWithQuery(<RuntimePill agent={mkAgent({ runtime_id: "rt-spark" })} />);
    expect(await screen.findByText(/Spark vLLM \(switchbar\)/)).toBeInTheDocument();
  });
});
