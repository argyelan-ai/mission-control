/**
 * GroupChatView — vitest der Integrationsschicht (ADR-075).
 *
 * What gets checked is what the room COMPOSES: header with goal, control buttons per
 * status, round divider at the right message, gate card only while
 * waiting, and that sending ends up at the stream hook. The building blocks themselves have
 * their own tests.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { GroupDetail, GroupMessage, GroupRoundInfo } from "@/lib/groupTypes";
import { EMPTY_GROUP_STREAM_STATE } from "@/lib/groupTypes";

const send = vi.fn();
const streamState = {
  messages: [] as GroupMessage[],
  state: { ...EMPTY_GROUP_STREAM_STATE },
  connected: true,
  loading: false,
  error: false,
  hasMoreBefore: false,
  send,
  sending: false,
  loadOlder: vi.fn(),
  loadingOlder: false,
  docVersion: null as number | null,
  refresh: vi.fn(),
  previews: {} as Record<string, { text: string; ts: string | null }>,
};

vi.mock("@/hooks/useGroupStream", () => ({
  useGroupStream: () => streamState,
}));

const rounds: { rounds: GroupRoundInfo[] } = { rounds: [] };
const startMock = vi.fn();
const pauseMock = vi.fn();
const stopMock = vi.fn();

vi.mock("@/lib/api", () => ({
  api: {
    groups: {
      rounds: () => Promise.resolve(rounds),
      start: (...args: unknown[]) => startMock(...args),
      pause: (...args: unknown[]) => pauseMock(...args),
      stop: (...args: unknown[]) => stopMock(...args),
      document: () => Promise.resolve({ rel_path: "x", content: "", version: null }),
    },
  },
}));

import { GroupChatView } from "./GroupChatView";

function mkGroup(overrides: Partial<GroupDetail> = {}): GroupDetail {
  return {
    id: "g1",
    thread_id: "t1",
    name: "Spark-Runde",
    goal: "DFlash2 vs vLLM entscheiden",
    status: "idle",
    lifecycle: "one_shot",
    lead_agent_id: "a1",
    max_rounds: 3,
    max_duration_minutes: null,
    budget_usd: null,
    budget_tokens: null,
    rounds_completed: 0,
    current_round_no: 0,
    result_doc_rel_path: "groups/spark/result.md",
    created_at: "2026-08-20T10:00:00Z",
    members: [
      { id: "a1", name: "Alpha", slug: "alpha", emoji: null, role: "lead", archived: false },
      { id: "a2", name: "Beta", slug: "beta", emoji: null, role: "member", archived: false },
    ],
    ...overrides,
  };
}

function mkMessage(overrides: Partial<GroupMessage> = {}): GroupMessage {
  return {
    id: `m${overrides.seq ?? 1}`,
    thread_id: "t1",
    seq: 1,
    sender_type: "agent",
    sender_id: "a2",
    message_type: "message",
    body: "Beitrag mit Quelle",
    mentions: [],
    created_at: "2026-08-20T10:01:00Z",
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  streamState.messages = [];
  streamState.state = { ...EMPTY_GROUP_STREAM_STATE };
  streamState.connected = true;
  streamState.docVersion = null;
  streamState.previews = {};
  rounds.rounds = [];
  startMock.mockResolvedValue(mkGroup({ status: "running" }));
  pauseMock.mockResolvedValue(mkGroup({ status: "paused" }));
  stopMock.mockResolvedValue(mkGroup({ status: "done" }));
});

describe("GroupChatView", () => {
  it("shows the group name and its goal in the header", () => {
    render(<GroupChatView group={mkGroup()} onGroupChanged={vi.fn()} />);
    expect(screen.getByText("Spark-Runde")).toBeInTheDocument();
    expect(screen.getByText(/DFlash2 vs vLLM entscheiden/)).toBeInTheDocument();
  });

  it("paints its own opaque surface under the notch strip (Operator-Befund 01.10.2026)", () => {
    // Same bug as ChatView #636 ("header is still half transparent"), here
    // never fixed: `pt-safe-top` reserves the notch strip, but without a
    // background on the SAME element the platform backdrop paints the scrolled
    // history through the header during iOS rubber-band overscroll — the top
    // message reads as half see-through. The fix puts `pt-safe-top` and the
    // surface token on one element, so the padding sits inside the painted box.
    const { container } = render(<GroupChatView group={mkGroup()} onGroupChanged={vi.fn()} />);
    const header = container.querySelector(".pt-safe-top");
    expect(header).not.toBeNull();
    expect(header?.className).toContain("bg-[var(--color-bg-surface)]");
  });

  it("offers the first round in the empty room and starts it", async () => {
    const onChanged = vi.fn();
    render(<GroupChatView group={mkGroup()} onGroupChanged={onChanged} />);
    fireEvent.click(screen.getByRole("button", { name: "Start the first round" }));
    await waitFor(() => expect(startMock).toHaveBeenCalledWith("g1"));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });

  it("shows pause while running and start while paused — never both", () => {
    const { rerender } = render(
      <GroupChatView group={mkGroup({ status: "running" })} onGroupChanged={vi.fn()} />,
    );
    expect(screen.getByRole("button", { name: "Pause" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start rounds" })).not.toBeInTheDocument();

    rerender(<GroupChatView group={mkGroup({ status: "paused" })} onGroupChanged={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Resume" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Pause" })).not.toBeInTheDocument();
  });

  it("asks before stopping and only then calls the API", async () => {
    render(<GroupChatView group={mkGroup({ status: "running" })} onGroupChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(stopMock).not.toHaveBeenCalled();
    expect(
      screen.getByText("The assignment gets closed. Transcript and result stay readable."),
    ).toBeInTheDocument();
    // The question is a modal window now: the page behind is hidden from it.
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(stopMock).toHaveBeenCalledWith("g1"));
  });

  it("puts a round divider in front of the round's brief message", async () => {
    streamState.messages = [
      mkMessage({ seq: 1, sender_type: "user", sender_id: null, body: "los gehts" }),
      mkMessage({ seq: 2, sender_type: "system", sender_id: null, body: "# Runden-Brief" }),
    ];
    rounds.rounds = [
      {
        id: "r1", round_no: 1, kind: "autonomous", brief_seq: 2, outcome: null, report: null,
        pending_speakers: [], has_doc_snapshot: false, tokens_used: null, cost_usd: null,
        started_at: null, finished_at: null,
      },
    ];
    render(<GroupChatView group={mkGroup({ status: "running" })} onGroupChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByText(/Round 1/)).toBeInTheDocument());
  });

  it("shows the gate card only while the group waits for the operator", () => {
    streamState.state = { ...EMPTY_GROUP_STREAM_STATE, gateQuestion: "1M-Kontext wichtiger?" };
    const { rerender } = render(
      <GroupChatView group={mkGroup({ status: "waiting_gate" })} onGroupChanged={vi.fn()} />,
    );
    expect(screen.getByText("The group is asking you")).toBeInTheDocument();
    expect(screen.getByText("1M-Kontext wichtiger?")).toBeInTheDocument();

    rerender(<GroupChatView group={mkGroup({ status: "running" })} onGroupChanged={vi.fn()} />);
    expect(screen.queryByText("The group is asking you")).not.toBeInTheDocument();
  });

  it("hands a typed message to the stream", async () => {
    render(<GroupChatView group={mkGroup()} onGroupChanged={vi.fn()} />);
    const box = screen.getByRole("textbox");
    fireEvent.change(box, { target: { value: "@beta what do you think?" } });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(send).toHaveBeenCalledWith("@beta what do you think?"));
  });

  it("stays truthful when the stream is gone", () => {
    streamState.connected = false;
    render(<GroupChatView group={mkGroup({ status: "running" })} onGroupChanged={vi.fn()} />);
    expect(screen.getByText("Status unknown — connection lost")).toBeInTheDocument();
  });

  it("shows what a member is typing live, under the messages, with its name", () => {
    streamState.messages = [mkMessage({ seq: 1 })];
    streamState.previews = { a1: { text: "I suggest DFlash2, because", ts: "T" } };
    render(<GroupChatView group={mkGroup({ status: "running" })} onGroupChanged={vi.fn()} />);
    const row = screen.getByTestId("group-preview-row");
    expect(row).toHaveTextContent("Alpha");
    expect(row).toHaveTextContent("I suggest DFlash2, because");
    // The preview sits BEHIND the history — where the contribution will land next.
    const log = screen.getByTestId("group-messages");
    expect(log.lastElementChild).toContainElement(row);
  });

  it("renders no preview row when nobody is typing", () => {
    render(<GroupChatView group={mkGroup({ status: "running" })} onGroupChanged={vi.fn()} />);
    expect(screen.queryByTestId("group-preview-row")).not.toBeInTheDocument();
  });

  it("opens every contribution by default — the room reads like a chat", () => {
    // Operator request 2026-09-08: no more collapsing, read the contributions cleanly
    // formatted. The earlier quiet mode (only the lead verdict open) is
    // history now; whoever wants quiet collapses everything via the button.
    streamState.messages = [
      mkMessage({ seq: 1, sender_id: "a2", body: "Beta: DFlash2 ist schneller." }),
      mkMessage({ seq: 2, sender_id: "a1", body: "Alpha als Mitglied: einverstanden." }),
      mkMessage({ seq: 3, sender_id: "a1", body: "ZIEL ERREICHT: DFlash2 wird Standard." }),
    ];
    render(<GroupChatView group={mkGroup({ status: "done" })} onGroupChanged={vi.fn()} />);
    const toggles = screen.getAllByTestId("group-contribution-toggle");
    expect(toggles.map((t) => t.getAttribute("aria-expanded"))).toEqual(["true", "true", "true"]);
    expect(screen.getAllByTestId("group-contribution-body")).toHaveLength(3);
  });

  it("folds and unfolds every contribution with the header button", async () => {
    const user = userEvent.setup({ delay: null });
    streamState.messages = [
      mkMessage({ seq: 1, sender_id: "a2", body: "Beta: DFlash2 ist schneller." }),
      mkMessage({ seq: 2, sender_id: "a1", body: "Alpha: einverstanden." }),
    ];
    render(<GroupChatView group={mkGroup({ status: "done" })} onGroupChanged={vi.fn()} />);
    const button = screen.getByTestId("group-fold-all");
    expect(button).toHaveAccessibleName("Collapse all");
    await user.click(button);
    expect(
      screen.getAllByTestId("group-contribution-toggle").map((t) => t.getAttribute("aria-expanded")),
    ).toEqual(["false", "false"]);
    expect(screen.queryAllByTestId("group-contribution-body")).toHaveLength(0);
    expect(button).toHaveAccessibleName("Expand all");

    // A single contribution may then be opened by hand again — and the
    // next bulk command still applies to all.
    await user.click(screen.getAllByTestId("group-contribution-toggle")[0]);
    expect(screen.getAllByTestId("group-contribution-body")).toHaveLength(1);
    await user.click(button);
    expect(screen.getAllByTestId("group-contribution-body")).toHaveLength(2);
  });
});
