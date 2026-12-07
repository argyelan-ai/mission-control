/**
 * ResultDocPanel — vitest (ADR-075).
 *
 * Covers: rendering content, empty state (also as a silent error case),
 * stepper loads the round snapshot, band + jump back to the live state,
 * pulse hint on rewrite and copying to the clipboard.
 *
 * `src/test-setup.ts` mocks next-intl against messages/en.json — so the
 * English labels are checked.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { ResultDocPanel } from "./ResultDocPanel";
import { api } from "@/lib/api";
import type { GroupDocument, GroupRoundInfo } from "@/lib/groupTypes";

vi.mock("@/lib/api", () => ({
  api: {
    groups: {
      document: vi.fn(),
      rounds: vi.fn(),
    },
  },
}));

const documentMock = vi.mocked(api.groups.document);
const roundsMock = vi.mocked(api.groups.rounds);

function mkRound(round_no: number, has_doc_snapshot = true): GroupRoundInfo {
  return {
    id: `round-${round_no}`,
    round_no,
    kind: "autonomous",
    brief_seq: null,
    outcome: "ok",
    report: null,
    pending_speakers: [],
    has_doc_snapshot,
    tokens_used: null,
    cost_usd: null,
    started_at: null,
    finished_at: null,
  };
}

function mkDoc(content: string, version: number | null = null): GroupDocument {
  return { rel_path: "groups/g1/result.md", content, version };
}

beforeEach(() => {
  vi.clearAllMocks();
  roundsMock.mockResolvedValue({ rounds: [] });
  documentMock.mockResolvedValue(mkDoc(""));
});

afterEach(() => {
  Reflect.deleteProperty(navigator, "clipboard");
});

describe("ResultDocPanel", () => {
  it("puts the verdict in the header instead of burying it under the goal", async () => {
    // The whole point of the rework (2026-08-22): whoever opens the panel wants to know ONE
    // thing. Before, the preamble for the lead agent stood at the very top,
    // then the self-typed goal — the answer only came in third place.
    documentMock.mockResolvedValue(
      mkDoc(
        "# Spark\n\n> Engine note for the lead.\n\n## Goal\n\nDecide the engine.\n\n" +
          "## Verdict\n\nDFlash2 wins on throughput.\n",
      ),
    );
    render(<ResultDocPanel groupId="g1" latestVersion={null} />);

    expect(await screen.findByTestId("result-verdict")).toHaveTextContent(
      "DFlash2 wins on throughput.",
    );
    expect(documentMock).toHaveBeenCalledWith("g1");
  });

  it("keeps every section shut and opens the one that is asked for", async () => {
    documentMock.mockResolvedValue(
      mkDoc("# S\n\n## Verdict\n\nShort answer.\n\n## Evidence\n\nThe long proof.\n"),
    );
    render(<ResultDocPanel groupId="g1" latestVersion={null} />);

    await screen.findByTestId("result-verdict");
    // Collapsed means: no body in the document. The preview line stays
    // visible — it is the reason one knows what is worth opening.
    expect(screen.queryByTestId("result-section-body")).not.toBeInTheDocument();

    const evidence = screen.getAllByTestId("result-section-toggle")[1];
    fireEvent.click(evidence);

    const body = await screen.findByTestId("result-section-body");
    expect(body).toHaveTextContent("The long proof.");
    // Only THE clicked section opens, not all.
    expect(screen.getAllByTestId("result-section-body")).toHaveLength(1);
  });

  it("moves the goal behind the sections that carry the answer", async () => {
    documentMock.mockResolvedValue(
      mkDoc("# S\n\n## Goal\n\nDecide.\n\n## Verdict\n\nDone.\n"),
    );
    render(<ResultDocPanel groupId="g1" latestVersion={null} />);

    await screen.findByTestId("result-verdict");
    const titles = screen.getAllByTestId("result-section-toggle").map((b) => b.textContent);
    expect(titles[0]).toContain("Verdict");
    expect(titles[titles.length - 1]).toContain("Goal");
  });

  it("tucks the engine's preamble away instead of leading with it", async () => {
    documentMock.mockResolvedValue(
      mkDoc("# S\n\n> Only the lead agent writes this file.\n\n## Verdict\n\nDone.\n"),
    );
    render(<ResultDocPanel groupId="g1" latestVersion={null} />);

    await screen.findByTestId("result-verdict");
    // Only the button is visible — the text only on request. It is not
    // thrown away: it explains the lead its duties and belongs to the document.
    expect(screen.queryByTestId("result-note-body")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("result-note-toggle"));
    expect(await screen.findByTestId("result-note-body")).toHaveTextContent("lead agent");
  });

  it("shows the empty state when the document has no content", async () => {
    documentMock.mockResolvedValue(mkDoc("   "));
    render(<ResultDocPanel groupId="g1" latestVersion={null} />);

    expect(
      await screen.findByText("No result yet — it grows with the first round."),
    ).toBeInTheDocument();
  });

  it("falls back to the empty state when loading fails, without surfacing an error", async () => {
    documentMock.mockRejectedValue(new Error("API 404: not found"));
    roundsMock.mockRejectedValue(new Error("API 500: boom"));
    render(<ResultDocPanel groupId="g1" latestVersion={null} />);

    expect(
      await screen.findByText("No result yet — it grows with the first round."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("result-timeline")).not.toBeInTheDocument();
  });

  it("hides the timeline while no round has a snapshot", async () => {
    roundsMock.mockResolvedValue({ rounds: [mkRound(1, false)] });
    documentMock.mockResolvedValue(mkDoc("live text"));
    render(<ResultDocPanel groupId="g1" latestVersion={null} />);

    expect(await screen.findByTestId("result-verdict")).toHaveTextContent("live text");
    expect(screen.queryByTestId("result-timeline")).not.toBeInTheDocument();
  });

  it("loads a round's snapshot when its point on the timeline is tapped", async () => {
    // Timeline instead of `‹ 2 of 3 ›`: on the phone a row
    // of tappable dots fits on one line, and one sees HOW MANY rounds there were.
    roundsMock.mockResolvedValue({ rounds: [mkRound(1), mkRound(2)] });
    documentMock.mockImplementation(async (_id: string, version?: number) =>
      version === 1 ? mkDoc("snapshot of round one", 1) : mkDoc("newest text"),
    );
    render(<ResultDocPanel groupId="g1" latestVersion={2} />);

    expect(await screen.findByTestId("result-verdict")).toHaveTextContent("newest text");

    fireEvent.click(screen.getByRole("button", { name: "Older version (round 1)" }));

    await waitFor(() => expect(documentMock).toHaveBeenCalledWith("g1", 1));
    expect(await screen.findByTestId("result-verdict")).toHaveTextContent("snapshot of round one");
  });

  it("jumps back to the live file, which is not the last snapshot", async () => {
    roundsMock.mockResolvedValue({ rounds: [mkRound(1), mkRound(2)] });
    documentMock.mockImplementation(async (_id: string, version?: number) =>
      version === 1 ? mkDoc("snapshot of round one", 1) : mkDoc("newest text"),
    );
    render(<ResultDocPanel groupId="g1" latestVersion={2} />);

    await screen.findByTestId("result-verdict");
    fireEvent.click(screen.getByRole("button", { name: "Older version (round 1)" }));
    await waitFor(() => expect(documentMock).toHaveBeenCalledWith("g1", 1));

    documentMock.mockClear();
    fireEvent.click(screen.getByTestId("result-newest"));

    await waitFor(() => expect(documentMock).toHaveBeenCalledWith("g1"));
    expect(await screen.findByTestId("result-verdict")).toHaveTextContent("newest text");
  });

  it("drops the previous group's document immediately when the group changes", async () => {
    roundsMock.mockResolvedValue({ rounds: [mkRound(1), mkRound(2)] });
    documentMock.mockImplementation(async (id: string, version?: number) => {
      if (id === "g1") return version === 1 ? mkDoc("g1 snapshot", 1) : mkDoc("g1 newest");
      return mkDoc("g2 newest");
    });
    const { rerender } = render(<ResultDocPanel groupId="g1" latestVersion={2} />);

    await waitFor(() =>
      expect(screen.getByTestId("result-verdict")).toHaveTextContent("g1 newest"),
    );
    fireEvent.click(screen.getByRole("button", { name: "Older version (round 1)" }));
    await waitFor(() =>
      expect(screen.getByTestId("result-verdict")).toHaveTextContent("g1 snapshot"),
    );

    documentMock.mockClear();
    rerender(<ResultDocPanel groupId="g2" latestVersion={2} />);

    // Not a single frame with the document of the old group under the new head.
    expect(screen.queryByTestId("result-verdict")).not.toBeInTheDocument();

    await waitFor(() => expect(documentMock).toHaveBeenCalledWith("g2"));
    expect(documentMock).not.toHaveBeenCalledWith("g2", 1);
    await waitFor(() =>
      expect(screen.getByTestId("result-verdict")).toHaveTextContent("g2 newest"),
    );
  });

  it("shows the rewriting hint only while updating", async () => {
    documentMock.mockResolvedValue(mkDoc("body"));
    const { rerender } = render(<ResultDocPanel groupId="g1" latestVersion={1} />);

    await screen.findByTestId("result-verdict");
    expect(screen.queryByText("being rewritten…")).not.toBeInTheDocument();

    rerender(<ResultDocPanel groupId="g1" latestVersion={1} updating />);
    expect(screen.getByText("being rewritten…")).toBeInTheDocument();
  });

  it("copies the shown content to the clipboard and confirms for a moment", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    documentMock.mockResolvedValue(mkDoc("copy me"));
    render(<ResultDocPanel groupId="g1" latestVersion={null} />);

    await screen.findByTestId("result-verdict");
    fireEvent.click(screen.getByTestId("result-copy"));

    await waitFor(() => expect(writeText).toHaveBeenCalledWith("copy me"));
    expect(await screen.findByText("Result copied")).toBeInTheDocument();
  });

  it("stays silent when the browser has no clipboard", async () => {
    Reflect.deleteProperty(navigator, "clipboard");
    documentMock.mockResolvedValue(mkDoc("copy me"));
    render(<ResultDocPanel groupId="g1" latestVersion={null} />);

    await screen.findByTestId("result-verdict");
    fireEvent.click(screen.getByTestId("result-copy"));

    await waitFor(() => expect(screen.getByText("Copy")).toBeInTheDocument());
    expect(screen.queryByText("Result copied")).not.toBeInTheDocument();
  });
});
