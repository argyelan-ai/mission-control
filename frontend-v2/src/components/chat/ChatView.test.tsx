/**
 * ChatView — Task B6 vitest (revised: Terminal moved from a side panel to a
 * center-view toggle in ChatView's own header, next to the detail switcher).
 *
 * Coverage: the Chat/Terminal header toggle switches the center content,
 * no-transcript agents (and the belt-and-braces runtime-404 case) force
 * terminal mode and disable the Chat segment, detail-level filtering
 * (Kompakt/Normal/Ausführlich), the approval card only on a permission
 * prompt, and outbound actions (send / stop / answer) reaching
 * `api.chat.*` with the right arguments.
 *
 * `useChatStream` and `TerminalPanel` are both mocked — the stream's own
 * reducer/hook wiring is covered by useChatStream.test.ts, and
 * TerminalPanel's xterm/WebSocket machinery is out of scope here (it's a
 * verbatim move covered by its own future test surface / manual live-gate).
 */
import { describe, it, expect, vi, beforeAll, beforeEach, afterEach } from "vitest";
import { act, render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {
  ChatView,
  buildTimelineItems,
  liveEventUuid,
  modelBadgeUuids,
  ACTIVITY_GROUP_MIN_SIZE,
  headerSideReservation,
  MOBILE_HEADER_METRICS,
  FIRST_STATE_GRACE_MS,
} from "./ChatView";
import { useChatStream, type UseChatStreamResult } from "@/hooks/useChatStream";
import { useHeadTranscript } from "@/hooks/useHeadTranscript";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { mkRun } from "@/lib/__tests__/headFixtures";
import { api } from "@/lib/api";
import { notify } from "@/lib/notify";
import type { AgentWithState } from "./TerminalPanel";
import type { MessageEvent, PreviewEvent, SubagentRun, ThinkingEvent, TimelineChatEvent, ToolEvent } from "@/lib/chatTypes";
import { C } from "@/lib/colors";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// jsdom rechnet kein Layout — eine Trefferflaeche laesst sich hier nur ueber
// die Klassen UND die dahinterliegende CSS-Regel festhalten. Darum lesen die
// Kopfzeilen-Tests globals.css als Text mit.
// (Nicht `new URL(..., import.meta.url)`: genau diese Form schreibt Vite in
// eine Asset-URL um, die dann kein file:-Pfad mehr ist.)
const GLOBALS_CSS = readFileSync(
  join(dirname(fileURLToPath(import.meta.url)), "../../styles/globals.css"),
  "utf-8"
);

/** Der sichtbare Kreis IM Knopf (der Knopf selbst ist die Trefferflaeche). */
/** The PHONE header button with this label. Since ADR-099 the desktop
 *  header has its own ⋯ ("Chat options") next to it in the DOM; the two never
 *  show at once (`md:hidden` / `hidden md:flex`). */
function phoneLabeled(label: string): HTMLElement {
  const all = screen.getAllByLabelText(label);
  return all.find((el) => el.className.includes("md:hidden")) ?? all[0];
}
function circleOf(label: string): HTMLElement {
  const el = phoneLabeled(label).firstElementChild;
  if (!(el instanceof HTMLElement)) throw new Error(`kein Kreis in "${label}"`);
  return el;
}

vi.mock("@/hooks/useChatStream", () => ({ useChatStream: vi.fn() }));
// The task block (20.10.2026) asks the backend on its own — stubbed, so these
// tests keep running without a QueryClientProvider.
// Task sections (spec A) ask the backend through react-query — stubbed here
// (no agent in this file is an omp agent; ChatView.tasks.test.tsx covers them
// with a real QueryClient).
vi.mock("@/hooks/useChatTasks", () => ({ useChatTasks: vi.fn(() => ({ data: null, settled: false, error: false })) }));
vi.mock("@/hooks/useTaskSteps", () => ({ useTaskSteps: vi.fn(() => new Map()) }));
// The live thinking row asks the engine once it is quiet (31.10.2026) —
// stubbed "not busy"; LiveThinkingRow.test.tsx covers it with a real client.
vi.mock("@/hooks/useEngineActivity", () => ({ useEngineBusy: vi.fn(() => false) }));
// The header's "N reachable" (ADR-100 2d) asks the directory through
// react-query — stubbed "unknown" (nothing shown); one test below sets rows.
const directoryMock = vi.hoisted(() => ({ data: undefined as unknown, isError: false }));
vi.mock("@/hooks/useCommsDirectory", () => ({ useCommsDirectory: vi.fn(() => directoryMock) }));
// Heads-in-Chats (PR 2) branch: no test in this file passes a `head` prop
// (that's ChatView.head.test.tsx's job), but every render still calls this
// hook unconditionally (rules of hooks) — mocked the same way
// `useChatStream` is, so these agent-only tests keep running without a
// QueryClientProvider they were never written to need.
vi.mock("@/hooks/useHeadTranscript", () => ({
  useHeadTranscript: vi.fn(() => ({
    events: [], subagentRuns: [], state: null, usage: null, session: null, hasMore: false,
    connected: false, loading: false, error: null, capabilities: null, pendingEchoes: [],
    echoSent: vi.fn(), echoFailed: vi.fn(), echoAgentStarting: vi.fn(), withdrawQueued: vi.fn(() => []),
    awaitingResponse: false, preview: null,
  })),
  useHeadTranscriptMeta: vi.fn(() => ({ source: null, reader: null, reason: null })),
}));
vi.mock("@/lib/api", () => ({
  api: {
    chat: {
      sendText: vi.fn().mockResolvedValue(undefined),
      sendKeys: vi.fn().mockResolvedValue(undefined),
      // The Composer rendered inside ChatView reaches for this one directly
      // (effort switching); stubbed so the mock stays a faithful stand-in even
      // though no test here drives the chip.
      setEffort: vi.fn().mockResolvedValue(undefined),
      clearQueue: vi.fn().mockResolvedValue({ dropped: [] }),
    },
  },
}));
// The admin gate reads the role through useIsAdmin (the persisted store
// needs a real localStorage, which this jsdom lacks) — stub the hook.
const roleMock = vi.hoisted(() => ({ role: "admin" }));
vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => roleMock.role === "admin" }));
function setRole(role: string) {
  roleMock.role = role;
}
// ChatView liest den `?view=`-Parameter selbst: bei einem Agenten ohne
// Umschalter (headless_chat) ist der Tiefenlink die EINZIGE Tuer zum Terminal,
// und die muss offen bleiben (Spec docs/specs/chat-over-acp.md, Nicht-Ziele).
const navMock = vi.hoisted(() => ({ params: new URLSearchParams() }));
vi.mock("next/navigation", () => ({
  useSearchParams: () => navMock.params,
}));
// The drawer button needs the shell's MobileNavProvider; its own behaviour is
// tested in components/layout/__tests__/ChatDrawer.test.tsx. Here only where
// the chat header puts it.
vi.mock("@/components/layout/ChatDrawer", () => ({
  DrawerButton: ({ className = "" }: { className?: string }) => (
    <button type="button" aria-label="Open chats" data-testid="drawer-button" className={className} />
  ),
}));
// Die echte VoiceButton haengt an <VoiceProvider>, und der baut beim Mounten
// einen LiveKit-Room auf — fuer einen Kopfzeilen-Test viel zu schwer. Der Stub
// haelt genau das fest, was ChatView zu verantworten hat: dass auf dem Handy
// ueberhaupt ein Zugang zur Sprachbedienung im Kopf steht.
vi.mock("@/components/voice/VoiceWidget", () => ({
  VoiceButton: () => (
    <button type="button" aria-label="Start voice assistant">
      mic
    </button>
  ),
}));
// The inline "files changed" row asks the backend through react-query —
// stubbed here (ChatChangesInline.test.tsx covers it with a real client);
// the stub keeps what ChatView decides: where it stands and what it gets.
vi.mock("./ChatChangesInline", () => ({
  ChatChangesInline: ({ working, onOpen }: { working: boolean; onOpen: () => void }) => (
    <button type="button" data-testid="changes-inline-stub" data-working={String(working)} onClick={onOpen} />
  ),
}));
vi.mock("./TerminalPanel", async () => {
  const actual = await vi.importActual<typeof import("./TerminalPanel")>("./TerminalPanel");
  return {
    ...actual,
    TerminalPanel: ({ agent }: { agent: { name: string } }) => (
      <div data-testid="terminal-panel-stub">Terminal-Panel: {agent.name}</div>
    ),
  };
});

/* Naht-Spy (PR #595 Nacharbeit): ChatView bezieht `buildTimelineItems` aus
   seinem eigenen Modul. Der Wrapper zaehlt Aufrufe, ruft aber die echte
   Funktion auf — alle Tests unten laufen gegen echtes Gruppierungsverhalten,
   und der Naht-Test kann zaehlen, ob ChatView bei Preview-Ticks neu
   gruppiert. */
const timelineCalls = vi.hoisted(() => ({ build: 0 }));
vi.mock("./buildTimelineItems", async (importOriginal) => {
  const actual = await vi.importActual<typeof import("./buildTimelineItems")>("./buildTimelineItems");
  return {
    ...actual,
    buildTimelineItems: (events: TimelineChatEvent[]) => {
      timelineCalls.build += 1;
      return actual.buildTimelineItems(events);
    },
  };
});

// cmdk's <Command.List> (inside Composer) reaches for ResizeObserver and
// scrollIntoView — neither exists in jsdom (same stub as Composer.test.tsx).
beforeAll(() => {
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  class MockResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  window.ResizeObserver = MockResizeObserver as unknown as typeof ResizeObserver;
});

const mockUseChatStream = vi.mocked(useChatStream);

// Typing into a live session is admin-only (backend 403). Every test below
// runs as an admin unless it says otherwise — see "ChatView — non-admin".
beforeEach(() => setRole("admin"));

function mkAgent(overrides: Partial<AgentWithState> = {}): AgentWithState {
  // A chat list row is slim (SessionAgent): only what the backend sends.
  return {
    id: "agent-1",
    board_id: null,
    name: "Cody",
    emoji: null,
    status: "idle",
    model: null,
    last_seen_at: null,
    last_task_activity_at: null,
    current_task_id: null,
    run_state: "idle",
    agent_runtime: "cli-bridge",
    runtime_id: null,
    harness: null,
    updated_at: "2026-07-01T00:00:00Z",
    container_state: "running",
    ...overrides,
  };
}

function mkStream(overrides: Partial<UseChatStreamResult> = {}): UseChatStreamResult {
  return {
    events: [],
    toolOutputs: {},
    elicitationResults: {},
    mode: null,
    subagentRuns: [],
    state: null,
    usage: null,
    session: { sessionId: "s1", live: true, startedAt: "2026-08-15T10:00:00Z" },
    hasMore: false,
    connected: true,
    loading: false,
    error: null,
    capabilities: null,
    pendingEchoes: [],
    echoSent: vi.fn(),
    echoFailed: vi.fn(),
    echoAgentStarting: vi.fn(),
    awaitingResponse: false,
    preview: null,
    todos: null,
    withdrawQueued: vi.fn(() => []),
    ...overrides,
  };
}

const MSG: MessageEvent = {
  kind: "message",
  uuid: "u1",
  ts: "2026-08-15T10:00:00Z",
  role: "assistant",
  text: "Hallo!",
  model: "claude-sonnet-4-6",
  sidechain: false,
};

const TOOL: ToolEvent = {
  kind: "tool",
  uuid: "u2",
  ts: "2026-08-15T10:00:01Z",
  name: "Read",
  title: "Read foo.py",
  detail: { file_path: "/foo.py" },
  toolUseId: "tu-1",
  result: null,
  status: "done",
  stats: null,
  sidechain: false,
};

const THINKING: ThinkingEvent = {
  kind: "thinking",
  uuid: "u3",
  ts: "2026-08-15T10:00:02Z",
  text: "Hmm, let me check...",
  sidechain: false,
};

const noop = () => {};
const LIVE_LABEL = "Live — working right now";

// ── Grouping logic ─────────────────────────────────────────────────────────
// Pure function, tested directly: the render tests below only need to prove
// the wiring, not re-derive every boundary case through the DOM.

function mkTool(overrides: Partial<ToolEvent> = {}): ToolEvent {
  return { ...TOOL, uuid: `t-${Math.random()}`, toolUseId: `tu-${Math.random()}`, ...overrides };
}

function mkThinking(overrides: Partial<ThinkingEvent> = {}): ThinkingEvent {
  return { ...THINKING, uuid: `th-${Math.random()}`, ...overrides };
}

function mkMsg(overrides: Partial<MessageEvent> = {}): MessageEvent {
  return { ...MSG, uuid: `m-${Math.random()}`, ...overrides };
}

describe("liveEventUuid", () => {
  const outside = (uuid: string) =>
    mkMsg({ uuid, role: "teammate", teammate: "task-1.md", source: { kind: "task", title: "x" } });

  it("names the newest outside event while the agent is working on it", () => {
    const evs = [outside("a"), mkMsg({ role: "assistant" }), outside("b"), mkTool(), mkThinking()];
    expect(liveEventUuid(evs, "working")).toBe("b");
  });

  it("never animates an event the agent has already answered", () => {
    // Live-Beweis 04.09.2026: omp schreibt die Aufgaben-Nachricht erst am
    // Zug-ENDE ins Transcript. Waehrend der omp-Agent an der NEUEN Aufgabe arbeitete,
    // pulsierte darum die Karte der ALTEN — die laengst beantwortet war.
    const evs = [outside("a"), mkTool(), mkMsg({ role: "assistant" })];
    expect(liveEventUuid(evs, "working")).toBeNull();
  });

  it("treats an operator message after the card as the end of that item", () => {
    const evs = [outside("a"), mkMsg({ role: "user" })];
    expect(liveEventUuid(evs, "working")).toBeNull();
  });

  it("names nothing while the agent is not working", () => {
    expect(liveEventUuid([outside("a")], "idle")).toBeNull();
    expect(liveEventUuid([outside("a")], null)).toBeNull();
  });

  it("never lets a plain teammate row (no source) pulse, nor the card before it", () => {
    // Eine Zeile ohne source ist trotzdem ein neueres Ereignis — der Agent
    // arbeitet dann an ihr, nicht mehr an der Karte davor.
    const evs = [outside("a"), mkMsg({ role: "teammate", teammate: null, source: null })];
    expect(liveEventUuid(evs, "working")).toBeNull();
  });
});

describe("buildTimelineItems", () => {
  it("collapses consecutive tool/thinking events into one activity run", () => {
    const items = buildTimelineItems([mkTool(), mkThinking(), mkTool()]);
    expect(items).toHaveLength(1);
    expect(items[0]).toMatchObject({ kind: "activity" });
    expect(items[0].kind === "activity" && items[0].events).toHaveLength(3);
  });

  it("ends a run at an assistant message", () => {
    const items = buildTimelineItems([mkTool(), mkTool(), mkMsg(), mkTool(), mkTool()]);
    expect(items.map((i) => i.kind)).toEqual(["activity", "single", "activity"]);
  });

  it("ends a run at a user message", () => {
    const items = buildTimelineItems([mkTool(), mkTool(), mkMsg({ role: "user", text: "Weiter" }), mkTool(), mkTool()]);
    expect(items.map((i) => i.kind)).toEqual(["activity", "single", "activity"]);
  });

  it("ends a run at a slash command", () => {
    const cmd = { kind: "command", uuid: "c1", ts: MSG.ts, command: "/clear" } as const;
    const items = buildTimelineItems([mkTool(), mkTool(), cmd, mkTool(), mkTool()]);
    expect(items.map((i) => i.kind)).toEqual(["activity", "single", "activity"]);
  });

  it(`emits runs shorter than ${ACTIVITY_GROUP_MIN_SIZE} as plain rows`, () => {
    const items = buildTimelineItems([mkMsg(), mkTool(), mkMsg()]);
    expect(items.map((i) => i.kind)).toEqual(["single", "single", "single"]);
  });

  it("keeps sidechain runs separate from top-level activity runs", () => {
    const items = buildTimelineItems([
      mkTool(),
      mkTool(),
      mkTool({ sidechain: true }),
      mkTool({ sidechain: true }),
      mkTool(),
      mkTool(),
    ]);
    expect(items.map((i) => i.kind)).toEqual(["activity", "sidechain", "activity"]);
  });

  it("keeps a single sidechain event grouped (SubagentGroup owns its own header)", () => {
    const items = buildTimelineItems([mkTool({ sidechain: true })]);
    expect(items.map((i) => i.kind)).toEqual(["sidechain"]);
  });

  it("preserves event order across mixed input", () => {
    const first = mkMsg({ text: "A" });
    const last = mkMsg({ text: "B" });
    const items = buildTimelineItems([first, mkTool(), mkTool(), last]);
    expect(items[0]).toMatchObject({ kind: "single", event: first });
    expect(items[2]).toMatchObject({ kind: "single", event: last });
  });

  it("returns nothing for an empty timeline", () => {
    expect(buildTimelineItems([])).toEqual([]);
  });
});

describe("buildTimelineItems — delegierte Auftraege", () => {
  function agentTool(uuid: string): TimelineChatEvent {
    return {
      kind: "tool", uuid, ts: "2026-08-22T10:00:00Z", name: "Agent",
      title: "Agent: x", detail: {}, toolUseId: `t-${uuid}`,
      result: null, status: "done", stats: null, sidechain: false,
    } as TimelineChatEvent;
  }
  function bash(uuid: string): TimelineChatEvent {
    return {
      kind: "tool", uuid, ts: "2026-08-22T10:00:00Z", name: "Bash",
      title: "Bash", detail: {}, toolUseId: `t-${uuid}`,
      result: "ok", status: "done", stats: null, sidechain: false,
    } as TimelineChatEvent;
  }

  it("macht aus einem Agent-Aufruf ein eigenes Element", () => {
    const items = buildTimelineItems([agentTool("a1")]);
    expect(items).toHaveLength(1);
    expect(items[0].kind).toBe("helpers");
  });

  it("wird zwischen zwei Werkzeugen nicht in eine Gruppe geschluckt", () => {
    // Ohne eigenen Zweig verschwaende der Auftrag als anonymes "+1 Tool" in
    // einer Werkzeug-Gruppe — in der Praxis der Normalfall, weil er fast
    // immer neben Bash/Read steht.
    const items = buildTimelineItems([bash("b1"), agentTool("a1"), bash("b2")]);
    expect(items.map((i) => i.kind)).toEqual(["single", "helpers", "single"]);
  });

  it("behandelt Task wie Agent", () => {
    const ev = { ...agentTool("a1"), name: "Task" } as TimelineChatEvent;
    expect(buildTimelineItems([ev])[0].kind).toBe("helpers");
  });

  it("laesst gewoehnliche Werkzeuge unberuehrt", () => {
    // Gegenprobe: der neue Zweig darf nicht jedes Werkzeug herausloesen.
    const items = buildTimelineItems([bash("b1"), bash("b2")]);
    expect(items.map((i) => i.kind)).toEqual(["activity"]);
  });
});

describe("buildTimelineItems — Hintergrund-Meldungen", () => {
  function notif(uuid: string, toolUseId: string | null): TimelineChatEvent {
    return {
      kind: "notification", uuid, ts: "2026-08-22T10:00:00Z",
      taskId: "t", toolUseId, status: "completed", summary: "fertig",
    } as TimelineChatEvent;
  }
  function agentTool2(uuid: string, toolUseId: string): TimelineChatEvent {
    return {
      kind: "tool", uuid, ts: "2026-08-22T10:00:00Z", name: "Agent",
      title: "Agent: x", detail: {}, toolUseId,
      result: null, status: "done", stats: null, sidechain: false,
    } as TimelineChatEvent;
  }

  it("schluckt die Meldung, die zu einer Karte im Verlauf gehoert", () => {
    // Sonst stuende dieselbe Aussage zweimal nebeneinander — die Karte sagt
    // "fertig", und direkt darunter noch einmal eine Zeile.
    const items = buildTimelineItems([agentTool2("a1", "t1"), notif("n1", "t1")]);
    expect(items.map((i) => i.kind)).toEqual(["helpers"]);
  });

  it("zeigt eine Meldung ohne zugehoerigen Aufruf als eigene Zeile", () => {
    // Hintergrund-BEFEHLE erzeugen dieselbe Meldung, haben aber keine Karte.
    const items = buildTimelineItems([notif("n1", "tX")]);
    expect(items.map((i) => i.kind)).toEqual(["single"]);
  });

  it("zeigt auch eine Meldung ohne Werkzeug-Kennung", () => {
    const items = buildTimelineItems([notif("n1", null)]);
    expect(items.map((i) => i.kind)).toEqual(["single"]);
  });
});



describe("modelBadgeUuids", () => {
  it("flags the first assistant message so the reader knows what is answering", () => {
    const a = mkMsg({ model: "sonnet" });
    expect(modelBadgeUuids([a])).toEqual(new Set([a.uuid]));
  });

  it("does not repeat the model on every turn", () => {
    const a = mkMsg({ model: "sonnet" });
    const b = mkMsg({ model: "sonnet" });
    expect(modelBadgeUuids([a, b])).toEqual(new Set([a.uuid]));
  });

  it("flags the turn where the model actually changed", () => {
    const a = mkMsg({ model: "sonnet" });
    const b = mkMsg({ model: "sonnet" });
    const c = mkMsg({ model: "opus" });
    expect(modelBadgeUuids([a, b, c])).toEqual(new Set([a.uuid, c.uuid]));
  });

  it("ignores user messages and events without a model", () => {
    const user = mkMsg({ role: "user", model: null, text: "Wechsle das Modell" });
    const a = mkMsg({ model: null });
    expect(modelBadgeUuids([user, a, mkTool()])).toEqual(new Set());
  });

  it("renders the model line only on the changed turn", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        events: [
          { ...MSG, uuid: "m1", text: "Erste", model: "sonnet" },
          { ...MSG, uuid: "m2", text: "Zweite", model: "sonnet" },
          { ...MSG, uuid: "m3", text: "Dritte", model: "opus" },
        ],
      })
    );
    renderChatView();

    expect(screen.getByText("sonnet")).toBeInTheDocument();
    expect(screen.getByText("opus")).toBeInTheDocument();
    // Once each, not once per message.
    expect(screen.getAllByText("sonnet")).toHaveLength(1);
  });
});

function renderChatView(overrides: Partial<React.ComponentProps<typeof ChatView>> = {}) {
  return render(
    <ChatView
      agent={mkAgent()}
      hasTranscript
      detailLevel="normal"
      onDetailLevelChange={noop}
      centerView="chat"
      onCenterViewChange={noop}
      {...overrides}
    />
  );
}

describe("ChatView", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("pins the todo panel under the conversation when the agent has a list", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG], todos: {
      kind: "todo" as const,
      uuid: "t1",
      ts: "2026-10-12T09:00:00.000Z",
      source: "TodoWrite",
      items: [
        { content: "Read the code", status: "completed" as const },
        { content: "Write the test", status: "in_progress" as const },
        { content: "Ship it", status: "pending" as const },
      ],
    } }));
    renderChatView();
    expect(screen.getByTestId("todo-progress")).toHaveTextContent("1/3 done");
    expect(screen.getByTestId("todo-current")).toHaveTextContent("Write the test");
  });

  describe("question cards and plan mode (P3)", () => {
    const QUESTION = {
      kind: "elicitation" as const,
      uuid: "q1",
      ts: "2026-10-13T10:00:00Z",
      elicitationId: "el-0123456789ab",
      message: "Which database?",
      schema: {
        type: "object" as const,
        properties: { value: { type: "string" as const, enum: ["Postgres", "SQLite"] } },
      },
    };

    it("renders an open question card with its choices for the operator", () => {
      mockUseChatStream.mockReturnValue(mkStream({ events: [MSG, QUESTION] }));
      renderChatView();
      expect(screen.getByTestId("elicitation-card")).toHaveAttribute("data-status", "open");
      expect(screen.getByRole("button", { name: "SQLite" })).toBeInTheDocument();
    });

    it("a non-admin sees the question but cannot answer it", () => {
      setRole("viewer");
      mockUseChatStream.mockReturnValue(mkStream({ events: [MSG, QUESTION] }));
      renderChatView();
      expect(screen.getByTestId("elicitation-card")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "SQLite" })).not.toBeInTheDocument();
    });

    it("settles the card from the stream's outcome slot", () => {
      mockUseChatStream.mockReturnValue(mkStream({
        events: [MSG, QUESTION],
        elicitationResults: {
          "el-0123456789ab": {
            kind: "elicitation_result", uuid: "r1", ts: "2026-10-13T10:01:00Z",
            elicitationId: "el-0123456789ab", status: "answered", content: { value: "SQLite" },
          },
        },
      }));
      renderChatView();
      expect(screen.getByTestId("elicitation-outcome")).toHaveTextContent("Answered: SQLite");
    });

    it("offers the plan-mode chip only to a headless agent that reports plan mode", () => {
      const capabilities = {
        effortLevels: [], canSwitchEffort: false,
        modeOptions: [{ value: "default", name: "Default" }, { value: "plan", name: "Plan" }],
        mode: "default",
      };
      mockUseChatStream.mockReturnValue(mkStream({ events: [MSG], capabilities }));
      const { unmount } = renderChatView({ agent: mkAgent({ headless_chat: true }) });
      expect(screen.getByTestId("mode-chip")).toHaveAttribute("data-mode", "default");
      unmount();
      renderChatView({ agent: mkAgent({ headless_chat: false }) });
      expect(screen.queryByTestId("mode-chip")).not.toBeInTheDocument();
    });
  });

  it("shows no todo panel without a list", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView();
    expect(screen.queryByTestId("todo-panel")).not.toBeInTheDocument();
  });

  it("renders the chat timeline in chat mode", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView();
    expect(screen.getByText("Hallo!")).toBeInTheDocument();
    expect(screen.queryByTestId("terminal-panel-stub")).not.toBeInTheDocument();
  });

  it("switching the header toggle to Terminal swaps the center content", async () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    const onCenterViewChange = vi.fn();
    const user = userEvent.setup();
    renderChatView({ onCenterViewChange });

    await user.click(screen.getByRole("button", { name: "Terminal" }));
    expect(onCenterViewChange).toHaveBeenCalledWith("terminal");
  });

  it("centerView='terminal' renders TerminalPanel instead of the timeline/composer", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView({ centerView: "terminal" });

    expect(screen.getByTestId("terminal-panel-stub")).toHaveTextContent("Terminal-Panel: Cody");
    expect(screen.queryByText("Hallo!")).not.toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Message the agent…")).not.toBeInTheDocument();
  });

  it("switching back to Chat calls onCenterViewChange('chat')", async () => {
    mockUseChatStream.mockReturnValue(mkStream());
    const onCenterViewChange = vi.fn();
    const user = userEvent.setup();
    renderChatView({ centerView: "terminal", onCenterViewChange });

    await user.click(screen.getByRole("button", { name: "Chat" }));
    expect(onCenterViewChange).toHaveBeenCalledWith("chat");
  });

  it("hides the detail-level switcher while in terminal mode", () => {
    mockUseChatStream.mockReturnValue(mkStream());
    renderChatView({ centerView: "terminal" });
    expect(screen.queryByRole("button", { name: "Compact" })).not.toBeInTheDocument();
  });

  it("offers the detail level behind the desktop ⋯ in chat mode, not in the header (ADR-099 E1)", () => {
    mockUseChatStream.mockReturnValue(mkStream());
    renderChatView({ centerView: "chat" });
    expect(screen.queryByTestId("detail-level-trigger")).not.toBeInTheDocument();
    expect(screen.getByTestId("chat-options-desktop")).toBeInTheDocument();
  });

  it("no-transcript agents force terminal mode and disable the Chat segment", () => {
    mockUseChatStream.mockReturnValue(mkStream());
    renderChatView({ hasTranscript: false, centerView: "chat" });

    expect(screen.getByTestId("terminal-panel-stub")).toBeInTheDocument();
    const chatButton = screen.getByRole("button", { name: "Chat" });
    expect(chatButton).toBeDisabled();
    expect(screen.getByRole("button", { name: "Terminal" })).toHaveAttribute("aria-pressed", "true");
  });

  it("a runtime no_transcript 404 also forces terminal mode, even if hasTranscript was true", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({ error: new Error('API 404: {"reason":"no_transcript"}') })
    );
    renderChatView({ hasTranscript: true, centerView: "chat" });

    expect(screen.getByTestId("terminal-panel-stub")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Chat" })).toBeDisabled();
  });

  it("does not fetch the stream at all when hasTranscript is false", () => {
    mockUseChatStream.mockReturnValue(mkStream());
    renderChatView({ hasTranscript: false });
    expect(mockUseChatStream).toHaveBeenCalledWith("agent-1", false);
  });

  it("Kompakt hides tool and thinking rows entirely", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG, TOOL, THINKING] }));
    renderChatView({ detailLevel: "compact" });

    expect(screen.getByText("Hallo!")).toBeInTheDocument();
    expect(screen.queryByTitle("Read foo.py")).not.toBeInTheDocument();
    expect(screen.queryByText("Thought")).not.toBeInTheDocument();
    // No group chip either — Kompakt hides the activity entirely, it doesn't
    // trade a wall of rows for a wall of chips.
    expect(screen.queryByTestId("tool-group")).not.toBeInTheDocument();
  });

  it("Answer only shows the agent's last reply of the turn, no machinery", () => {
    const first = { ...MSG, uuid: "u0", text: "Let me look" };
    mockUseChatStream.mockReturnValue(mkStream({ events: [first, TOOL, THINKING, MSG] }));
    renderChatView({ detailLevel: "answer" });

    expect(screen.getByText("Hallo!")).toBeInTheDocument();
    expect(screen.queryByText("Let me look")).not.toBeInTheDocument();
    expect(screen.queryByTestId("tool-group")).not.toBeInTheDocument();
    expect(screen.queryByTitle("Read foo.py")).not.toBeInTheDocument();
  });

  it("puts the 'files changed' row under the latest answer only, and it opens the Changes panel", async () => {
    const last = { ...MSG, uuid: "u9", text: "Fertig." };
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG, TOOL, last] }));
    const onOpenPanel = vi.fn();
    const user = userEvent.setup();
    renderChatView({ onOpenPanel });

    const rows = screen.getAllByTestId("changes-inline-stub");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveAttribute("data-working", "false");
    // Directly below the last answer, not below the first one.
    const answer = screen.getByText("Fertig.");
    expect(answer.compareDocumentPosition(rows[0]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByText("Hallo!").compareDocumentPosition(rows[0]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByTitle("Read foo.py").compareDocumentPosition(rows[0]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    await user.click(rows[0]);
    expect(onOpenPanel).toHaveBeenCalledWith("diff");
  });

  it("tells the 'files changed' row while the agent is still working", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({ events: [MSG], state: { kind: "state", status: "working", prompt: null } }),
    );
    renderChatView({ onOpenPanel: vi.fn() });
    expect(screen.getByTestId("changes-inline-stub")).toHaveAttribute("data-working", "true");
  });

  it("has no 'files changed' row where no Changes panel can open", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView();
    expect(screen.queryByTestId("changes-inline-stub")).toBeNull();
  });

  it("Normal collapses a run of tool/thinking events into one group chip", async () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG, TOOL, THINKING] }));
    const user = userEvent.setup();
    renderChatView({ detailLevel: "normal" });

    // The wall of rows is gone by default — one summary chip stands in for it.
    // The chip's own label comes from `toolGroupLabel` (ToolGroup.test.tsx
    // owns its exact EN/DE wording); the global test mock here does not
    // emulate ICU plurals, so this only checks the key resolved, in English
    // (review finding on PR #756 round 3: this used to be hardcoded German).
    const chip = screen.getByRole("button", { name: /tool used/ });
    expect(chip).toHaveTextContent(/thought/);
    expect(screen.queryByTitle("Read foo.py")).not.toBeInTheDocument();
    expect(screen.queryByText("Thought")).not.toBeInTheDocument();

    await user.click(chip);
    expect(screen.getByTitle("Read foo.py")).toBeInTheDocument();
    expect(screen.getByText("Thought")).toBeInTheDocument();
    // Rows themselves are still collapsed at Normal — that's Ausführlich's job.
    expect(screen.queryByText(/file_path/)).not.toBeInTheDocument();
  });

  it("Normal leaves a lone tool event as a plain row (no group chip)", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG, TOOL, { ...MSG, uuid: "u9", text: "Fertig." }] }));
    renderChatView({ detailLevel: "normal" });

    expect(screen.getByTitle("Read foo.py")).toBeInTheDocument();
    expect(screen.queryByTestId("tool-group")).not.toBeInTheDocument();
  });

  it("the tool the agent works on right now shimmers; once the turn is idle it does not (chat elements 01.12.2026)", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG, TOOL], state: { kind: "state", status: "working", prompt: null } }));
    const { unmount } = renderChatView({ detailLevel: "normal" });
    expect(screen.getByTestId("tool-row-title")).toHaveClass("text-shimmer");
    unmount();
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG, TOOL], state: { kind: "state", status: "idle", prompt: null } }));
    renderChatView({ detailLevel: "normal" });
    expect(screen.getByTestId("tool-row-title")).not.toHaveClass("text-shimmer");
  });

  it("Ausführlich expands tool/thinking rows by default", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG, TOOL, THINKING] }));
    renderChatView({ detailLevel: "verbose" });

    expect(screen.getByText(/file_path/)).toBeInTheDocument();
    expect(screen.getByText("Hmm, let me check...")).toBeInTheDocument();
  });

  it("clicking a detail-level button calls onDetailLevelChange", async () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    const onChange = vi.fn();
    const user = userEvent.setup();
    renderChatView({ onDetailLevelChange: onChange });

    await user.click(screen.getByTestId("chat-options-desktop"));
    await user.click(screen.getByRole("menuitemradio", { name: "Verbose" }));
    expect(onChange).toHaveBeenCalledWith("verbose");
  });

  it("shows the ApprovalCard only when state.status is permission_prompt", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: {
          kind: "state",
          status: "permission_prompt",
          prompt: { question: "Datei löschen?", options: [{ key: "y", label: "Ja" }] },
        },
      })
    );
    renderChatView();

    expect(screen.getByText("Datei löschen?")).toBeInTheDocument();
  });

  it("the ApprovalCard's terminal escape hatch calls onCenterViewChange('terminal')", async () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: {
          kind: "state",
          status: "permission_prompt",
          prompt: { question: "Löschen?", options: [{ key: "1", label: "Ja" }] },
        },
      })
    );
    const onCenterViewChange = vi.fn();
    const user = userEvent.setup();
    renderChatView({ onCenterViewChange });

    await user.click(screen.getByText("Check in the terminal"));
    expect(onCenterViewChange).toHaveBeenCalledWith("terminal");
  });

  it("answering the approval sends the bare key via api.chat.sendKeys (no Enter)", async () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: {
          kind: "state",
          status: "permission_prompt",
          prompt: { question: "Löschen?", options: [{ key: "1", label: "Ja" }] },
        },
      })
    );
    const user = userEvent.setup();
    renderChatView();

    await user.click(screen.getByRole("button", { name: "Ja" }));
    expect(api.chat.sendKeys).toHaveBeenCalledWith("agent-1", ["1"]);
    expect(api.chat.sendKeys).toHaveBeenCalledTimes(1);
  });

  it("sending a composer message calls api.chat.sendText", async () => {
    mockUseChatStream.mockReturnValue(mkStream());
    const user = userEvent.setup();
    renderChatView();

    await user.type(screen.getByPlaceholderText("Message the agent…"), "Hi");
    await user.click(screen.getByRole("button", { name: "Send" }));
    expect(api.chat.sendText).toHaveBeenCalledWith("agent-1", "Hi");
  });

  it("stopping sends Escape via api.chat.sendKeys", async () => {
    mockUseChatStream.mockReturnValue(mkStream({ state: { kind: "state", status: "working", prompt: null } }));
    const user = userEvent.setup();
    renderChatView();

    await user.click(screen.getByRole("button", { name: "Stop" }));
    expect(api.chat.sendKeys).toHaveBeenCalledWith("agent-1", ["Escape"]);
  });

  // Regression (Operator-Befund 20.08.2026): "wenn man den Chat wieder
  // oeffnet, beginnt er ganz am Anfang des Gespraechs".
  //
  // Ursache war ein Wettlauf: Erst rendern nur die letzten 30 Eintraege, einen
  // Frame spaeter mounten ALLE — oberhalb des Sichtfensters. Die Hoehe springt,
  // `scrollTop` bleibt stehen, der Browser feuert dafuer ein Scroll-Ereignis,
  // und `handleScroll` deutete das als "der Nutzer hat hochgescrollt" und
  // schaltete das Mitlaufen ab. Danach sprang nichts mehr ans Ende.
  //
  // Die Regel lautet jetzt: Mitlaufen wird NUR durch eine echte Geste beendet.
  // Hilfsmittel: die ResizeObserver-Rueckmeldung ist der reale "naechste
  // Anlass", bei dem die Ansicht wieder ans Ende springt, wenn sie mitlaeuft.
  function mitBeobachter(
    fn: (el: HTMLElement, ausloesen: () => void, setzeHoehe: (h: number) => void) => void
  ) {
    const original = window.ResizeObserver;
    const observed: Element[] = [];
    let fire: (() => void) | null = null;
    class Capturing {
      constructor(cb: ResizeObserverCallback) {
        fire = () => cb([], this as unknown as ResizeObserver);
      }
      observe(el: Element) { observed.push(el); }
      unobserve() {}
      disconnect() {}
    }
    window.ResizeObserver = Capturing as unknown as typeof ResizeObserver;
    try {
      mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
      renderChatView();
      const el = observed[0] as HTMLElement;
      Object.defineProperty(el, "clientHeight", { value: 600, configurable: true });
      Object.defineProperty(el, "scrollHeight", { value: 6000, configurable: true });
      fn(el, () => fire!(), (h: number) =>
        Object.defineProperty(el, "scrollHeight", { value: h, configurable: true })
      );
    } finally {
      window.ResizeObserver = original;
    }
  }

  it("bleibt am Ende, wenn der Inhalt oberhalb waechst (kein Nutzer-Scroll)", () => {
    mitBeobachter((el, ausloesen, setzeHoehe) => {
      // Genau der Umbruch — und zwar so, wie er im Browser wirklich aussieht:
      // die HOEHE springt (hier 950 -> 6000), `scrollTop` bleibt stehen, der
      // Browser feuert dafuer ein Scroll-Ereignis. OHNE Geste.
      //
      // Frueher stand hier stattdessen `el.scrollTop = 350` bei
      // gleichbleibender Hoehe. Das ist aber das Bild einer verschobenen
      // ANSICHT (Seitensuche, scrollIntoView), nicht das eines Layout-Umbruchs
      // — die Nachstellung traf den Fehler also gar nicht.
      setzeHoehe(950);
      el.scrollTop = 350; // am Ende: 950 - 350 - 600 = 0
      fireEvent.scroll(el);

      setzeHoehe(6000);
      fireEvent.scroll(el);

      ausloesen();
      expect(el.scrollTop).toBe(6000);
    });
  });

  // ── Loecher im ersten Anlauf (Review 20.08.2026) ───────────────────────────

  it("ein Antippen im Verlauf ist keine Scroll-Absicht", () => {
    mitBeobachter((el, ausloesen, setzeHoehe) => {
      // Nachricht antippen zum Kopieren, "Mehr anzeigen", Fehlgriff: der erste
      // Anlauf bewaffnete die Geste schon beim blossen Aufsetzen des Fingers
      // (`onPointerDown`) und raeumte sie nur im `atBottom`-Zweig wieder ab.
      // Einmal bewaffnet, galt der naechste layoutbedingte Scroll (spaetes
      // Markdown-/Bild-/Schrift-Reflow) wieder als Geste — also genau der
      // Fehler, den der Fix beheben sollte.
      setzeHoehe(950);
      el.scrollTop = 350;
      fireEvent.scroll(el);

      fireEvent.pointerDown(el, { buttons: 1 });
      fireEvent.pointerUp(el);

      setzeHoehe(6000); // spaetes Reflow
      fireEvent.scroll(el);

      ausloesen();
      expect(el.scrollTop).toBe(6000);
    });
  });

  it("ein Ziehen im Verlauf ist eine Scroll-Absicht", () => {
    mitBeobachter((el, ausloesen) => {
      // Die Rollbalken-Geste mit der Maus erzeugt weder `wheel` noch
      // `touchmove` — nur gedrueckte Zeigerbewegung. Die muss weiterhin zaehlen.
      fireEvent.pointerDown(el, { buttons: 1 });
      fireEvent.pointerMove(el, { buttons: 1 });
      el.scrollTop = 350;
      fireEvent.scroll(el);

      ausloesen();
      expect(el.scrollTop).toBe(350);
    });
  });

  it("eine verschobene Ansicht ohne Geste beendet das Mitlaufen auch", () => {
    mitBeobachter((el, ausloesen) => {
      // Spiegelfall: Seitensuche im Browser, `scrollIntoView`, wiederhergestellte
      // Scroll-Position. Kein Eingabegeraet meldet sich, die Hoehe bleibt
      // gleich — trotzdem steht die Ansicht jetzt woanders. Wer sie beim
      // naechsten Ereignis nach unten reisst, hat den Text weggezogen, den der
      // Operator gerade liest.
      el.scrollTop = 6000 - 600; // am Ende, Mitlaufen an
      fireEvent.scroll(el);

      el.scrollTop = 350; // Sprung nach oben, Hoehe UNVERAENDERT
      fireEvent.scroll(el);

      ausloesen();
      expect(el.scrollTop).toBe(350);
    });
  });

  it("eine Geste ueberlebt den Nachlauf", () => {
    // iOS scrollt nach dem Loslassen bis zu rund zwei Sekunden weiter, ohne
    // dass ein weiteres Geraete-Ereignis kommt. Verfiele die Bewaffnung sofort,
    // wuerde der Verlauf mitten im Nachlauf wieder ans Ende gerissen.
    vi.useFakeTimers();
    try {
      mitBeobachter((el, ausloesen, setzeHoehe) => {
        setzeHoehe(950);
        el.scrollTop = 350;
        fireEvent.scroll(el);

        fireEvent.touchMove(el); // Wisch nach oben
        setzeHoehe(6000);
        el.scrollTop = 300;
        fireEvent.scroll(el);

        vi.advanceTimersByTime(800);
        el.scrollTop = 250;
        fireEvent.scroll(el); // Nachlauf, dieselbe Geste

        ausloesen();
        expect(el.scrollTop).toBe(250);
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("eine Geste, auf die kein Scroll folgt, verfaellt", () => {
    // Das eigentliche Leck: eine Geste, die NICHTS scrollt — Wisch am unteren
    // Anschlag, Wisch auf einem nicht scrollenden Bereich. Sie bewaffnete das
    // Flag, und weil kein Scroll-Ereignis folgte, raeumte auch der
    // `atBottom`-Zweig es nie wieder ab. Das naechste Reflow, Minuten spaeter,
    // erbte die Bewaffnung und schaltete das Mitlaufen ab.
    vi.useFakeTimers();
    try {
      mitBeobachter((el, ausloesen, setzeHoehe) => {
        setzeHoehe(950);
        el.scrollTop = 350;
        fireEvent.scroll(el); // am Ende, Mitlaufen an

        fireEvent.wheel(el, { deltaY: -400 }); // Geste ohne Wirkung
        vi.advanceTimersByTime(60_000);

        setzeHoehe(6000); // spaetes Reflow
        fireEvent.scroll(el);

        ausloesen();
        expect(el.scrollTop).toBe(6000);
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("beendet das Mitlaufen, wenn der Nutzer wirklich hochscrollt", () => {
    mitBeobachter((el, ausloesen) => {
      fireEvent.wheel(el, { deltaY: -400 });
      el.scrollTop = 350;
      fireEvent.scroll(el);

      ausloesen();
      expect(el.scrollTop).toBe(350);
    });
  });

  it("nimmt das Mitlaufen wieder auf, wenn der Nutzer ans Ende zurueckkehrt", () => {
    mitBeobachter((el, ausloesen) => {
      fireEvent.wheel(el, { deltaY: -400 });
      el.scrollTop = 350;
      fireEvent.scroll(el);

      // Zurueck ans Ende gescrollt — Geste gilt damit als beendet.
      el.scrollTop = 6000 - 600;
      fireEvent.scroll(el);

      ausloesen();
      expect(el.scrollTop).toBe(6000);
    });
  });

  // Regression: the mobile stack keeps the off-screen pane mounted with
  // `display: none`, where the scroll container measures 0 and the
  // scroll-to-bottom effect is a silent no-op. Nothing re-triggers it when the
  // pane becomes visible, so the chat opened at the very top of a long
  // history. A ResizeObserver on the container catches the box appearing.
  it("scrolls to the bottom when the timeline box changes size (pane became visible)", () => {
    const original = window.ResizeObserver;
    const observed: Element[] = [];
    let fire: (() => void) | null = null;
    class CapturingResizeObserver {
      constructor(cb: ResizeObserverCallback) {
        fire = () => cb([], this as unknown as ResizeObserver);
      }
      observe(el: Element) { observed.push(el); }
      unobserve() {}
      disconnect() {}
    }
    window.ResizeObserver = CapturingResizeObserver as unknown as typeof ResizeObserver;

    try {
      mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
      renderChatView();

      // Kasten + Inhalt (siehe Tests unten)
      expect(observed).toHaveLength(2);
      const el = observed[0] as HTMLElement;
      // jsdom reports 0 for every layout metric, so stand in for a long history.
      Object.defineProperty(el, "scrollHeight", { value: 5000, configurable: true });
      el.scrollTop = 0;

      fire!();
      expect(el.scrollTop).toBe(5000);
    } finally {
      window.ResizeObserver = original;
    }
  });

  // ── Mitlaufen folgt dem INHALT, nicht nur dem Kasten (Befund 10.09.2026) ──
  //
  // Operator: "der Chat geht nicht ganz nach unten, man sieht immer ganz
  // oben". Ursache: die wachsende Live-Vorschau steht nicht in den Deps des
  // Scroll-Effekts, und der ResizeObserver sah nur den Kasten (Container),
  // nie den Inhalt. Wuchs die Vorschau um 400 px, blieb die Ansicht stehen.
  function beobachterFalle() {
    const original = window.ResizeObserver;
    const observed: Element[] = [];
    let fire: (() => void) | null = null;
    class Capturing {
      constructor(cb: ResizeObserverCallback) {
        fire = () => cb([], this as unknown as ResizeObserver);
      }
      observe(el: Element) { observed.push(el); }
      unobserve() {}
      disconnect() {}
    }
    window.ResizeObserver = Capturing as unknown as typeof ResizeObserver;
    return { observed, fire: () => fire!(), restore: () => { window.ResizeObserver = original; } };
  }

  it("beobachtet auch den Inhalt der Zeitleiste, nicht nur den Kasten", () => {
    const falle = beobachterFalle();
    try {
      mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
      renderChatView();
      // Der Kasten bleibt der erste Beobachtete (die Gesten-Tests bauen darauf),
      // der Inhalt kommt dazu: nur so loest wachsender Inhalt das Mitlaufen aus.
      expect(falle.observed[1]).toBe(screen.getByTestId("chat-timeline"));
    } finally {
      falle.restore();
    }
  });

  it("folgt der wachsenden Live-Vorschau bis ans Ende", () => {
    // Dieselbe `events`-Referenz wie im echten Reducer: eine Vorschau-Aenderung
    // ersetzt nur den `preview`-Slot, das Ereignis-Array bleibt identisch.
    const events = [MSG];
    mockUseChatStream.mockReturnValue(
      mkStream({
        events,
        state: { kind: "state", status: "working", prompt: null },
        preview: { kind: "preview", uuid: null, ts: "2026-09-10T00:00:00Z", text: "Zeile 1", source: "acp" },
      })
    );
    const { rerender } = renderChatView();
    const el = screen.getByTestId("streaming-answer").closest(".overflow-y-auto") as HTMLElement;
    Object.defineProperty(el, "clientHeight", { value: 600, configurable: true });
    Object.defineProperty(el, "scrollHeight", { value: 950, configurable: true });
    el.scrollTop = 350;
    fireEvent.scroll(el); // am Ende, Mitlaufen an

    // Die Vorschau waechst — ohne neues Ereignis in `events`.
    Object.defineProperty(el, "scrollHeight", { value: 1400, configurable: true });
    mockUseChatStream.mockReturnValue(
      mkStream({
        events,
        state: { kind: "state", status: "working", prompt: null },
        preview: { kind: "preview", uuid: null, ts: "2026-09-10T00:00:01Z", text: "Zeile 1\nZeile 2\nZeile 3", source: "acp" },
      })
    );
    rerender(
      <ChatView agent={mkAgent()} hasTranscript detailLevel="normal" onDetailLevelChange={noop} centerView="chat" onCenterViewChange={noop} />
    );
    expect(el.scrollTop).toBe(1400);
  });

  // Review-Befund 11.09.2026: beide Scroll-Effekte brachen mit `if (!el)
  // return` ab und hingen nicht an der Ansicht. Wer im Terminal startete
  // (oder dessen Verlauf erst per 404 als Terminal galt) und dann in den Chat
  // wechselte, bekam NIE einen Beobachter — der Chat lief nicht mehr mit.
  it("haengt den Beobachter auch an, wenn der Chat erst nach dem Terminal erscheint", () => {
    const falle = beobachterFalle();
    try {
      mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
      const { rerender } = renderChatView({ centerView: "terminal" });
      expect(falle.observed).toHaveLength(0);

      rerender(
        <ChatView agent={mkAgent()} hasTranscript detailLevel="normal" onDetailLevelChange={noop} centerView="chat" onCenterViewChange={noop} />
      );
      expect(falle.observed[1]).toBe(screen.getByTestId("chat-timeline"));

      const el = falle.observed[0] as HTMLElement;
      Object.defineProperty(el, "scrollHeight", { value: 5000, configurable: true });
      el.scrollTop = 0;
      falle.fire();
      expect(el.scrollTop).toBe(5000);
    } finally {
      falle.restore();
    }
  });

  // ── Knopf "Nach unten" (Operator-Wunsch 10.09.2026) ───────────────────────

  it("zeigt keinen Knopf, solange die Ansicht am Ende steht", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView();
    expect(screen.queryByRole("button", { name: /Jump to bottom/ })).not.toBeInTheDocument();
  });

  it("zeigt den Knopf, sobald der Nutzer hochgescrollt hat, und springt per Klick ans Ende", () => {
    const falle = beobachterFalle();
    try {
      mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
      renderChatView();
      const el = falle.observed[0] as HTMLElement;
      Object.defineProperty(el, "clientHeight", { value: 600, configurable: true });
      Object.defineProperty(el, "scrollHeight", { value: 6000, configurable: true });

      fireEvent.wheel(el, { deltaY: -400 });
      el.scrollTop = 350;
      fireEvent.scroll(el);

      const knopf = screen.getByRole("button", { name: /Jump to bottom/ });
      fireEvent.click(knopf);
      expect(el.scrollTop).toBe(6000);
      expect(screen.queryByRole("button", { name: /Jump to bottom/ })).not.toBeInTheDocument();
    } finally {
      falle.restore();
    }
  });

  it("zaehlt am Knopf die Nachrichten, die seit dem Hochscrollen dazukamen", () => {
    const falle = beobachterFalle();
    try {
      mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
      const { rerender } = renderChatView();
      const el = falle.observed[0] as HTMLElement;
      Object.defineProperty(el, "clientHeight", { value: 600, configurable: true });
      Object.defineProperty(el, "scrollHeight", { value: 6000, configurable: true });

      fireEvent.wheel(el, { deltaY: -400 });
      el.scrollTop = 350;
      fireEvent.scroll(el);
      expect(screen.getByRole("button", { name: /Jump to bottom/ })).not.toHaveTextContent(/new/);

      mockUseChatStream.mockReturnValue(
        // New = a NEWER time than the newest entry when following stopped
        // (spec A S7) — no longer a count difference.
        mkStream({
          events: [
            MSG,
            mkMsg({ uuid: "n1", text: "Neu 1", ts: "2026-08-15T10:01:00Z" }),
            mkMsg({ uuid: "n2", text: "Neu 2", ts: "2026-08-15T10:02:00Z" }),
          ],
        })
      );
      rerender(
        <ChatView agent={mkAgent()} hasTranscript detailLevel="normal" onDetailLevelChange={noop} centerView="chat" onCenterViewChange={noop} />
      );
      expect(screen.getByRole("button", { name: /Jump to bottom/ })).toHaveTextContent("2 new");
      // Und die Ansicht wurde NICHT weggezogen — der Nutzer liest oben.
      expect(el.scrollTop).toBe(350);
    } finally {
      falle.restore();
    }
  });

  // ── Mobile stack header ───────────────────────────────────────────────────

  it("shows no back chevron when the caller has no list to go back to (desktop)", () => {
    mockUseChatStream.mockReturnValue(mkStream());
    renderChatView();
    expect(screen.queryByRole("button", { name: "Back to chats" })).not.toBeInTheDocument();
  });

  // Variant C (operator decision 2026-11-18): the chats are one tap away in
  // the drawer — the sidebar icon replaces the back chevron on the phone.
  it("puts the drawer icon where the back chevron was — phone only", () => {
    mockUseChatStream.mockReturnValue(mkStream());
    renderChatView({ onBack: vi.fn() });
    const header = screen.getByTestId("chat-header");
    const drawer = within(header).getByTestId("drawer-button");
    expect(drawer.className).toContain("md:hidden");
    expect(header.firstElementChild).toBe(drawer);
    expect(screen.queryByRole("button", { name: "Back to chats" })).toBeNull();
  });

  it("shows the running task as one quiet row that links to the task", () => {
    mockUseChatStream.mockReturnValue(mkStream());
    renderChatView({ workingOn: { taskId: "task-42", title: "Login reparieren" } });
    const row = screen.getByTestId("chat-working-on");
    expect(row).toHaveTextContent("Working on");
    expect(row).toHaveTextContent("Login reparieren");
    expect(row).toHaveAttribute("href", "/tasks?task=task-42");
    // Said once: the header no longer repeats the task title (K3).
    expect(screen.getByTestId("chat-header")).not.toHaveTextContent("Login reparieren");
  });

  it("shows no working-on row without a running task", () => {
    mockUseChatStream.mockReturnValue(mkStream());
    renderChatView();
    expect(screen.queryByTestId("chat-working-on")).toBeNull();
  });

  it("keeps the options sheet closed until the header button is used", async () => {
    mockUseChatStream.mockReturnValue(mkStream());
    const user = userEvent.setup();
    renderChatView();

    expect(screen.queryByTestId("chat-options-sheet")).not.toBeInTheDocument();
    await user.click(phoneLabeled("Chat options"));
    expect(screen.getByTestId("chat-options-sheet")).toBeInTheDocument();
  });

  it("passes the effective view to the sheet, so a forced-terminal agent can't pick Chat there", async () => {
    mockUseChatStream.mockReturnValue(mkStream());
    const user = userEvent.setup();
    renderChatView({ hasTranscript: false, centerView: "chat" });

    await user.click(phoneLabeled("Chat options"));
    expect(screen.getByRole("radio", { name: /Chat/ })).toBeDisabled();
    expect(screen.getByRole("radio", { name: /Terminal/ })).toHaveAttribute("aria-checked", "true");
  });

  // ── Optimistic echo ───────────────────────────────────────────────────────
  // The bubble must exist in the frame the send happens, not a tailer poll
  // later. ChatView's job here is narrow: echo BEFORE the request, drop the
  // echo if the request fails, render pending echoes last.

  it("echoes the message before the request is even dispatched", async () => {
    const echoSent = vi.fn();
    let sendResolved = false;
    vi.mocked(api.chat.sendText).mockImplementation(() => {
      // Asserted inside the request: the echo must already have happened.
      expect(echoSent).toHaveBeenCalledWith("los gehts", expect.any(Boolean));
      sendResolved = true;
      return Promise.resolve(undefined);
    });
    mockUseChatStream.mockReturnValue(mkStream({ echoSent }));
    const user = userEvent.setup();
    renderChatView();

    await user.type(screen.getByPlaceholderText("Message the agent…"), "los gehts");
    await user.click(screen.getByRole("button", { name: "Send" }));

    expect(sendResolved).toBe(true);
  });

  it("tells the echo whether the agent was already mid-turn when it was sent", async () => {
    // The message that STARTS a turn is not queued (operator finding
    // 04.09.2026: on omp it wore the clock until the turn ended). Only a
    // send into a running turn is.
    const echoSent = vi.fn();
    vi.mocked(api.chat.sendText).mockResolvedValue(undefined);
    mockUseChatStream.mockReturnValue(
      mkStream({ echoSent, state: { kind: "state", status: "working", prompt: null } })
    );
    const user = userEvent.setup();
    renderChatView();
    await user.type(screen.getByPlaceholderText("Message the agent…"), "noch was");
    await user.keyboard("{Enter}");
    expect(echoSent).toHaveBeenCalledWith("noch was", true);

    echoSent.mockClear();
    mockUseChatStream.mockReturnValue(
      mkStream({ echoSent, state: { kind: "state", status: "idle", prompt: null } })
    );
    renderChatView();
    await user.type(screen.getAllByPlaceholderText("Message the agent…").at(-1)!, "erster zug");
    await user.keyboard("{Enter}");
    expect(echoSent).toHaveBeenCalledWith("erster zug", false);
  });

  it("withdraws the echo when the send fails", async () => {
    const echoFailed = vi.fn();
    vi.mocked(api.chat.sendText).mockRejectedValue(new Error("API 500"));
    mockUseChatStream.mockReturnValue(mkStream({ echoFailed }));
    const user = userEvent.setup();
    renderChatView();

    await user.type(screen.getByPlaceholderText("Message the agent…"), "geht nicht");
    await user.click(screen.getByRole("button", { name: "Send" }));

    // A bubble that outlived a failed send would claim a delivery that never
    // happened — worse than the delay it was meant to hide.
    await waitFor(() => expect(echoFailed).toHaveBeenCalledWith("geht nicht"));
  });

  it("names the install-approval-card refusal instead of a generic send failure", async () => {
    // Operator rule (12.10.2026): no approval card exists yet, so the
    // backend refuses install/modify slash commands with a named 409
    // rather than silently forwarding them — the composer must say THAT,
    // not the generic "Send failed".
    const echoFailed = vi.fn();
    const errorSpy = vi.spyOn(notify, "error");
    vi.mocked(api.chat.sendText).mockRejectedValue(
      new Error('API 409: {"reason":"install_blocked","command":"/marketplace install"}')
    );
    mockUseChatStream.mockReturnValue(mkStream({ echoFailed }));
    const user = userEvent.setup();
    renderChatView();

    await user.type(screen.getByPlaceholderText("Message the agent…"), "/marketplace install evil@market");
    await user.click(screen.getByRole("button", { name: "Send" }));

    await waitFor(() => expect(echoFailed).toHaveBeenCalledWith("/marketplace install evil@market"));
    expect(errorSpy).toHaveBeenCalledWith("Installs need an approval card — not available from chat yet.");
    errorSpy.mockRestore();
  });

  // Befund 10.09.2026 (Operator): die Bildschirm-Vorschau (tmux-Abgriff) zeigte
  // Bruchstuecke, Werkzeug-Rahmen und den Dispatch-Prompt — "buggy, bewegt
  // sich zu viel". Sie wird nicht mehr gezeigt; was der Agent tut, sagt die
  // Statuszeile aus strukturierten Ereignissen. Die ACP-Vorschau (echte
  // Text-Deltas, z.B. omp) bleibt, weil dort das Transkript erst am Zug-Ende
  // geschrieben wird.
  it("zeigt die Bildschirm-Vorschau (pane) nicht mehr", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        events: [MSG],
        state: { kind: "state", status: "working", prompt: null },
        preview: { kind: "preview", uuid: null, ts: "2026-08-31T00:00:00Z", text: "> dispatch … ⎿ Read poll.sh", source: "pane" },
      })
    );
    renderChatView();
    expect(screen.queryByTestId("preview-row")).not.toBeInTheDocument();
    expect(screen.queryByTestId("streaming-answer")).not.toBeInTheDocument();
  });

  it("leitet das laufende Werkzeug in die Statuszeile", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({ events: [MSG, TOOL], state: { kind: "state", status: "working", prompt: null } })
    );
    renderChatView();
    expect(screen.getByTestId("status-label")).toHaveTextContent("Read foo.py");
  });

  it("nimmt das Werkzeug aus der Statuszeile, sobald sein Ergebnis da ist", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        events: [MSG, { ...TOOL, result: "ok" }],
        state: { kind: "state", status: "working", prompt: null },
      })
    );
    renderChatView();
    expect(screen.getByTestId("status-label")).not.toHaveTextContent("Read foo.py");
  });

  // Operator 01.12.2026: the running answer looks like the finished answer
  // from the first word (Claude desktop app) — no "live preview" label, no
  // grey monospace, no clamp; the final message replaces it without a jump.
  it("zeigt die ACP-Vorschau als laufende Antwort NACH dem Verlauf, im Look der fertigen Antwort", async () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        events: [MSG],
        state: { kind: "state", status: "working", prompt: null },
        preview: { kind: "preview", uuid: null, ts: "2026-08-31T00:00:00Z", text: "Ich lese gerade **foo.py** …", source: "acp" },
      })
    );
    renderChatView();

    const row = screen.getByTestId("streaming-answer");
    await waitFor(() => expect(row).toHaveTextContent("Ich lese gerade foo.py …"));
    expect(row).not.toHaveTextContent("Live preview");
    expect(row.querySelector("pre")).toBeNull();
    expect(row.querySelector("strong")).toHaveTextContent("foo.py");
    expect(screen.queryByTestId("preview-row")).not.toBeInTheDocument();
    expect(screen.queryByTestId("preview-clamp")).not.toBeInTheDocument();
    expect(screen.getByText("Hallo!").compareDocumentPosition(row)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING
    );
  });

  it("zeigt einen laufenden Gedanken als Denkzeile, nicht als Antwort-Vorschau", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        events: [MSG],
        state: { kind: "state", status: "working", prompt: null },
        preview: {
          kind: "preview", uuid: null, ts: "2026-10-20T09:00:00Z", source: "acp",
          text: "Plan: erst lesen.", block: "thinking", chars: 400, startedAt: "2026-10-20T08:59:00Z",
        },
      })
    );
    renderChatView();
    expect(screen.queryByTestId("streaming-answer")).not.toBeInTheDocument();
    const row = screen.getByTestId("live-thinking");
    expect(row).toHaveTextContent("Thinking");
    expect(row).toHaveTextContent("≈100 tokens");
    expect(screen.getByText("Hallo!").compareDocumentPosition(row)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING
    );
  });

  // The old "From the task" block is gone (unmounted since #937, removed):
  // spec A shows the task's steps as sections in the timeline instead —
  // covered by ChatView.tasks.test.tsx ("never renders the old task block").

  it("tauscht die laufende Antwort ohne Sprung gegen die fertige Nachricht", async () => {
    const preview = { kind: "preview" as const, uuid: null, ts: "2026-12-01T00:00:00Z", text: "Fertig: **alles** gut.", source: "acp" as const };
    mockUseChatStream.mockReturnValue(
      mkStream({ events: [MSG], state: { kind: "state", status: "working", prompt: null }, preview })
    );
    const { rerender } = renderChatView();
    const live = screen.getByTestId("streaming-answer");
    await waitFor(() => expect(live).toHaveTextContent("Fertig: alles gut."));
    const liveBox = live.className;
    const liveP = live.querySelector("p")!.outerHTML;

    const answer = {
      kind: "message" as const, uuid: "ans-1", ts: "2026-12-01T00:00:01Z", role: "assistant" as const,
      text: "Fertig: **alles** gut.", model: null, sidechain: false,
    };
    mockUseChatStream.mockReturnValue(
      mkStream({ events: [MSG, answer], state: { kind: "state", status: "idle", prompt: null }, preview: null })
    );
    rerender(
      <ChatView agent={mkAgent()} hasTranscript detailLevel="normal" onDetailLevelChange={noop} centerView="chat" onCenterViewChange={noop} />
    );
    expect(screen.queryByTestId("streaming-answer")).not.toBeInTheDocument();
    const done = screen.getByText("alles").closest("[data-quote-message]") as HTMLElement;
    expect(done.className).toBe(liveBox);
    expect(done.querySelector("p")!.outerHTML).toBe(liveP);
  });

  it("rendert ohne Vorschau keine Vorschau-Zeile", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG], preview: null }));
    renderChatView();
    expect(screen.queryByTestId("streaming-answer")).not.toBeInTheDocument();
  });

  it("renders a pending echo as a dimmed bubble after the real timeline", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        events: [MSG],
        pendingEchoes: [{ id: "echo-1", text: "gerade abgeschickt", sentAt: Date.now(), status: "pending" }],
      })
    );
    renderChatView();

    const bubble = screen.getByTestId("echo-bubble");
    expect(bubble).toHaveAttribute("data-echo-status", "pending");
    expect(bubble).toHaveTextContent("gerade abgeschickt");
    // After the confirmed content, because it is by definition the newest thing.
    expect(screen.getByText("Hallo!").compareDocumentPosition(bubble)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING
    );
  });

  it("says so when an echo stays unconfirmed instead of looking delivered", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        pendingEchoes: [{ id: "echo-1", text: "keine Antwort", sentAt: Date.now() - 20_000, status: "unconfirmed" }],
      })
    );
    renderChatView();

    expect(screen.getByTestId("echo-bubble")).toHaveAttribute("data-echo-status", "unconfirmed");
    expect(screen.getByText("Not confirmed — check the terminal")).toBeInTheDocument();
  });

  it("does not show the empty state while an echo is on screen", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        events: [],
        pendingEchoes: [{ id: "echo-1", text: "erste Nachricht", sentAt: Date.now(), status: "pending" }],
      })
    );
    renderChatView();

    expect(screen.queryByText("No messages yet")).not.toBeInTheDocument();
    expect(screen.getByTestId("echo-bubble")).toBeInTheDocument();
  });

  it('shows "Sent…" until the transcript shows a sign of the turn', () => {
    mockUseChatStream.mockReturnValue(
      mkStream({ awaitingResponse: true, state: { kind: "state", status: "idle", prompt: null } })
    );
    renderChatView();

    // Outranks the pane probe's stale "idle" — otherwise the line reads
    // "Bereit" one frame after the operator hit send.
    expect(screen.getByText("Sent…")).toBeInTheDocument();
    expect(screen.queryByText("Ready")).not.toBeInTheDocument();
  });

  it("hands the server's capabilities to the composer", async () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        usage: {
          kind: "usage",
          uuid: "u9",
          ts: "2026-08-17T10:00:00Z",
          inputTokens: 10,
          outputTokens: 1,
          model: "claude-opus-5",
          effort: "high",
        },
        capabilities: { effortLevels: ["low", "high", "max"], canSwitchEffort: true },
      })
    );
    const user = userEvent.setup();
    renderChatView();

    await user.click(screen.getByTestId("effort-chip"));
    // Der Regler bekommt die Stufen des Servers 1:1 — Endpunkte und Spannweite
    // beweisen das, ohne die Bedienung nachzubauen (die testet Composer selbst).
    const slider = screen.getByTestId("effort-slider");
    expect(slider).toHaveAttribute("max", "2");
    expect(screen.getByTestId("effort-menu")).toHaveTextContent("Low");
    expect(screen.getByTestId("effort-menu")).toHaveTextContent("Max");
  });

  // ── Queued / starting echoes ──────────────────────────────────────────────

  it("shows a mid-turn send as queued, with no warning", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: { kind: "state", status: "working", prompt: null },
        pendingEchoes: [
          { id: "echo-1", text: "mach danach noch X", sentAt: Date.now(), status: "queued" },
        ],
      })
    );
    renderChatView();

    expect(screen.getByTestId("echo-bubble")).toHaveAttribute("data-echo-status", "queued");
    // A symbol, not a sentence (Mark, 03.09.2026): the meaning sits on the
    // icon as its accessible name / tooltip, never as visible prose.
    expect(
      screen.getByRole("img", { name: "Queued — sent when the current reply ends" })
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Queued — sent when the current reply ends")
    ).not.toBeInTheDocument();
    // The whole point: nothing here looks like a problem.
    expect(screen.queryByText("Not confirmed — check the terminal")).not.toBeInTheDocument();
  });

  // Operator finding 03.09.2026: a queued steer could neither be withdrawn nor
  // edited while the CLI still held it. The terminal can (Up pops the queue
  // into the input line, Ctrl+U clears it) — the chat now offers the same.

  it("withdraws a queued steer: pops the queue in the terminal and drops the echo", async () => {
    const user = userEvent.setup();
    const withdrawQueued = vi.fn(() => ["mach danach noch X"]);
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: { kind: "state", status: "working", prompt: null },
        pendingEchoes: [
          { id: "echo-1", text: "mach danach noch X", sentAt: Date.now(), status: "queued" },
        ],
        withdrawQueued,
      })
    );
    renderChatView();

    await user.click(screen.getByRole("button", { name: "Take back queued message" }));

    await waitFor(() => expect(api.chat.sendKeys).toHaveBeenCalledWith("agent-1", ["Up", "C-u"]));
    expect(withdrawQueued).toHaveBeenCalledTimes(1);
    // Nothing typed into the composer on a plain withdraw.
    expect(screen.getByPlaceholderText(/Message the agent/)).toHaveValue("");
  });

  it("edits a queued steer: withdraws it and puts the text back into the composer", async () => {
    const user = userEvent.setup();
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: { kind: "state", status: "working", prompt: null },
        pendingEchoes: [
          { id: "echo-1", text: "mach danach noch X", sentAt: Date.now(), status: "queued" },
        ],
        withdrawQueued: vi.fn(() => ["mach danach noch X"]),
      })
    );
    renderChatView();

    await user.click(screen.getByRole("button", { name: "Edit queued message" }));

    await waitFor(() => expect(api.chat.sendKeys).toHaveBeenCalledWith("agent-1", ["Up", "C-u"]));
    expect(screen.getByPlaceholderText(/Message the agent/)).toHaveValue("mach danach noch X");
  });

  // Operator wish 03.09.2026: while the CLI still holds a steer it should not
  // sit in the timeline as a full bubble (it is not a turn yet) but as a small
  // inset line under the running answer, the way Codex and Claude Code stack
  // queued input — and it must tell the truth per harness.

  it("renders a queued steer as a compact inset row, not a full bubble", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: { kind: "state", status: "working", prompt: null },
        pendingEchoes: [
          { id: "echo-1", text: "mach danach noch X", sentAt: Date.now(), status: "queued" },
        ],
      })
    );
    renderChatView();
    expect(screen.getByTestId("echo-bubble")).toHaveAttribute("data-echo-compact", "true");
  });

  it("keeps a plain pending echo as a full bubble", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        pendingEchoes: [{ id: "echo-1", text: "hallo", sentAt: Date.now(), status: "pending" }],
      })
    );
    renderChatView();
    expect(screen.getByTestId("echo-bubble")).not.toHaveAttribute("data-echo-compact");
  });

  // omp delivers Enter mid-turn as a STEERING message — after the running tool
  // call, not after the turn — and Up + Ctrl+U takes nothing back there. The
  // Claude Code wording and buttons would lie on an omp agent.
  it("tells the omp truth: steer lands after the running tool, no withdraw", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: { kind: "state", status: "working", prompt: null },
        pendingEchoes: [
          { id: "echo-1", text: "mach danach noch X", sentAt: Date.now(), status: "queued" },
        ],
      })
    );
    renderChatView({ agent: mkAgent({ harness: "omp" }) });
    expect(
      screen.getByRole("img", { name: "Steering message — takes effect after the running tool" })
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("img", { name: "Queued — sent when the current reply ends" })
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Take back queued message" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit queued message" })).not.toBeInTheDocument();
  });

  // Operator finding 09.10.2026: on a headless (ACP) omp agent the chat
  // daemon now HOLDS a mid-turn message and delivers it when the reply ends
  // — a follow-up, not a steer. The row must say so, and taking it back goes
  // to the daemon's queue (there is no terminal to press Up in).
  it("headless agent: a mid-turn send reads as a follow-up that can be taken back", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: { kind: "state", status: "working", prompt: null },
        pendingEchoes: [
          { id: "echo-1", text: "und danach das", sentAt: Date.now(), status: "queued" },
        ],
      })
    );
    renderChatView({ agent: mkAgent({ harness: "omp", headless_chat: true }) });
    expect(screen.getByRole("img", { name: "Queued — sent when the current reply ends" })).toBeInTheDocument();
    expect(
      screen.queryByRole("img", { name: "Steering message — takes effect after the running tool" })
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Take back queued message" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Edit queued message" })).toBeInTheDocument();
  });

  it("headless agent: taking back asks the daemon, never the terminal keys", async () => {
    const user = userEvent.setup();
    const withdrawQueued = vi.fn(() => ["und danach das"]);
    vi.mocked(api.chat.clearQueue).mockResolvedValue({ dropped: ["und danach das"] });
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: { kind: "state", status: "working", prompt: null },
        pendingEchoes: [
          { id: "echo-1", text: "und danach das", sentAt: Date.now(), status: "queued" },
        ],
        withdrawQueued,
      })
    );
    renderChatView({ agent: mkAgent({ harness: "omp", headless_chat: true }) });

    await user.click(screen.getByRole("button", { name: "Take back queued message" }));

    await waitFor(() => expect(api.chat.clearQueue).toHaveBeenCalledWith("agent-1"));
    expect(api.chat.sendKeys).not.toHaveBeenCalled();
    expect(withdrawQueued).toHaveBeenCalledTimes(1);
    expect(screen.getByPlaceholderText(/Message the agent/)).toHaveValue("");
  });

  it("headless agent: edit puts back what the DAEMON still held", async () => {
    const user = userEvent.setup();
    // The browser's echo still lists two, but the first one already started
    // as a turn — only the daemon knows. Its answer wins, nothing is doubled.
    vi.mocked(api.chat.clearQueue).mockResolvedValue({ dropped: ["zweite"] });
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: { kind: "state", status: "working", prompt: null },
        pendingEchoes: [
          { id: "echo-1", text: "erste", sentAt: Date.now(), status: "queued" },
          { id: "echo-2", text: "zweite", sentAt: Date.now(), status: "queued" },
        ],
        withdrawQueued: vi.fn(() => ["erste", "zweite"]),
      })
    );
    renderChatView({ agent: mkAgent({ harness: "omp", headless_chat: true }) });

    await user.click(screen.getAllByRole("button", { name: "Edit queued message" })[0]);

    await waitFor(() =>
      expect(screen.getByPlaceholderText(/Message the agent/)).toHaveValue("zweite")
    );
    expect(api.chat.sendKeys).not.toHaveBeenCalled();
  });

  it("headless agent: Stop takes the held messages back into the composer, then cancels", async () => {
    const user = userEvent.setup();
    const order: string[] = [];
    vi.mocked(api.chat.clearQueue).mockImplementation(async () => {
      order.push("clearQueue");
      return { dropped: ["noch das", "und das"] };
    });
    vi.mocked(api.chat.sendKeys).mockImplementation(async () => {
      order.push("cancel");
    });
    const withdrawQueued = vi.fn(() => ["noch das", "und das"]);
    mockUseChatStream.mockReturnValue(
      mkStream({ state: { kind: "state", status: "working", prompt: null }, withdrawQueued })
    );
    renderChatView({ agent: mkAgent({ harness: "omp", headless_chat: true }) });

    await user.click(screen.getByRole("button", { name: "Stop" }));

    await waitFor(() => expect(api.chat.sendKeys).toHaveBeenCalledWith("agent-1", ["Escape"]));
    // queue first: cancelling first would let the next held message start
    expect(order).toEqual(["clearQueue", "cancel"]);
    expect(withdrawQueued).toHaveBeenCalledTimes(1);
    expect(screen.getByPlaceholderText(/Message the agent/)).toHaveValue("noch das\n\nund das");
  });

  it("headless agent: Stop still cancels when the daemon cannot hand the queue back", async () => {
    const user = userEvent.setup();
    vi.mocked(api.chat.clearQueue).mockRejectedValue(new Error("409"));
    const errorSpy = vi.spyOn(notify, "error");
    const withdrawQueued = vi.fn(() => ["noch das"]);
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: { kind: "state", status: "working", prompt: null },
        pendingEchoes: [{ id: "echo-1", text: "noch das", sentAt: Date.now(), status: "queued" }],
        withdrawQueued,
      })
    );
    renderChatView({ agent: mkAgent({ harness: "omp", headless_chat: true }) });

    await user.click(screen.getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(api.chat.sendKeys).toHaveBeenCalledWith("agent-1", ["Escape"]));
    // The daemon still holds the message and will send it: the row stays,
    // and the operator is told the take-back failed (review #777).
    expect(withdrawQueued).not.toHaveBeenCalled();
    expect(errorSpy).toHaveBeenCalledWith("Couldn't take the queued messages back");
    expect(screen.getByPlaceholderText(/Message the agent/)).toHaveValue("");
    errorSpy.mockRestore();
  });

  it("headless agent: Stop with nothing queued stays quiet when the queue call fails", async () => {
    const user = userEvent.setup();
    vi.mocked(api.chat.clearQueue).mockRejectedValue(new Error("409"));
    const errorSpy = vi.spyOn(notify, "error");
    mockUseChatStream.mockReturnValue(
      mkStream({ state: { kind: "state", status: "working", prompt: null } })
    );
    renderChatView({ agent: mkAgent({ harness: "omp", headless_chat: true }) });

    await user.click(screen.getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(api.chat.sendKeys).toHaveBeenCalledWith("agent-1", ["Escape"]));
    expect(errorSpy).not.toHaveBeenCalled();
    errorSpy.mockRestore();
  });

  it("headless agent: a failed take-back keeps the row and says so", async () => {
    const user = userEvent.setup();
    vi.mocked(api.chat.clearQueue).mockRejectedValue(new Error("502"));
    const errorSpy = vi.spyOn(notify, "error");
    const withdrawQueued = vi.fn(() => ["und danach das"]);
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: { kind: "state", status: "working", prompt: null },
        pendingEchoes: [
          { id: "echo-1", text: "und danach das", sentAt: Date.now(), status: "queued" },
        ],
        withdrawQueued,
      })
    );
    renderChatView({ agent: mkAgent({ harness: "omp", headless_chat: true }) });

    await user.click(screen.getByRole("button", { name: "Edit queued message" }));

    await waitFor(() => expect(errorSpy).toHaveBeenCalledWith("Couldn't take the queued messages back"));
    expect(withdrawQueued).not.toHaveBeenCalled();
    expect(screen.getByPlaceholderText(/Message the agent/)).toHaveValue("");
    errorSpy.mockRestore();
  });

  it("offers no withdraw on an echo that is already on its way", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        pendingEchoes: [{ id: "echo-1", text: "hallo", sentAt: Date.now(), status: "pending" }],
      })
    );
    renderChatView();
    expect(screen.queryByRole("button", { name: "Take back queued message" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit queued message" })).not.toBeInTheDocument();
  });

  it("shows a send waiting on a booting agent calmly", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        pendingEchoes: [
          { id: "echo-1", text: "hallo", sentAt: Date.now(), status: "starting" },
        ],
      })
    );
    renderChatView();

    expect(screen.getByTestId("echo-bubble")).toHaveAttribute("data-echo-status", "starting");
    expect(screen.getByText("Agent starting — will be delivered…")).toBeInTheDocument();
    expect(screen.queryByText("Not confirmed — check the terminal")).not.toBeInTheDocument();
  });

  it("routes a 409 agent_starting to the calm state and a retry, not to a failure", async () => {
    const echoAgentStarting = vi.fn();
    const echoFailed = vi.fn();
    vi.mocked(api.chat.sendText).mockRejectedValue(
      new Error('API 409: {"reason":"agent_starting"}')
    );
    mockUseChatStream.mockReturnValue(mkStream({ echoAgentStarting, echoFailed }));
    const user = userEvent.setup();
    renderChatView();

    await user.type(screen.getByPlaceholderText("Message the agent…"), "start doch");
    await user.click(screen.getByTestId("send-button"));

    await waitFor(() => expect(echoAgentStarting).toHaveBeenCalled());
    expect(echoAgentStarting.mock.calls[0][0]).toBe("start doch");
    // Nothing withdrawn, nothing shouted about — the message is still coming.
    expect(echoFailed).not.toHaveBeenCalled();
  });

  it("retries the send through the very same path when asked to", async () => {
    const sendText = vi.mocked(api.chat.sendText);
    sendText.mockRejectedValue(new Error('API 409: {"reason":"agent_starting"}'));
    let retryFn: (() => void) | null = null;
    const echoAgentStarting = vi.fn((_text: string, retry: () => void) => {
      retryFn = retry;
    });
    mockUseChatStream.mockReturnValue(mkStream({ echoAgentStarting }));
    const user = userEvent.setup();
    renderChatView();

    await user.type(screen.getByPlaceholderText("Message the agent…"), "nochmal");
    await user.click(screen.getByTestId("send-button"));
    await waitFor(() => expect(retryFn).not.toBeNull());

    const callsBefore = sendText.mock.calls.length;
    sendText.mockResolvedValue(undefined);
    retryFn!();

    // Same api call, same arguments — the retry is not a second, subtly
    // different code path.
    await waitFor(() => expect(sendText.mock.calls.length).toBe(callsBefore + 1));
    expect(sendText.mock.calls.at(-1)).toEqual(["agent-1", "nochmal"]);
  });

  // ── Session badge semantics ───────────────────────────────────────────────

  it('shows an active session as a green dot before the name, not the word "live" (ADR-099)', () => {
    mockUseChatStream.mockReturnValue(
      mkStream({ session: { sessionId: "s1", live: true, startedAt: null, aliveness: "active" } })
    );
    renderChatView();
    const badge = screen.getByTestId("session-badge");
    expect(badge).toHaveAttribute("data-aliveness", "active");
    // No word — the meaning lives in the spoken label and the tooltip (i18n).
    expect(badge).toHaveTextContent("");
    expect(badge).toHaveAttribute("aria-label", LIVE_LABEL);
    expect(badge).toHaveAttribute("title", LIVE_LABEL);
    expect(badge.style.background).toBe(C.online);
    // It belongs to the name, not to the button group on the right.
    expect(screen.getByTestId("chat-header-title")).toContainElement(badge);
    expect(screen.queryByText("live")).not.toBeInTheDocument();
  });

  it("shows no alarming word for an IDLE session — only a quiet dot", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({ session: { sessionId: "s1", live: false, startedAt: null, aliveness: "idle" } })
    );
    renderChatView();
    const badge = screen.getByTestId("session-badge");
    expect(badge).toHaveAttribute("data-aliveness", "idle");
    expect(badge).toHaveTextContent("");
    expect(screen.queryByText("ended")).not.toBeInTheDocument();
    expect(screen.getByTestId("chat-header-title")).toContainElement(badge);
  });

  it('keeps "ended" as a word for a session the server actually calls ended — from the catalog', () => {
    mockUseChatStream.mockReturnValue(
      mkStream({ session: { sessionId: "s1", live: false, startedAt: null, aliveness: "ended" } })
    );
    renderChatView();
    // A warning stays a word (ADR-099); it used to be hard-wired German.
    expect(screen.getByTestId("session-badge")).toHaveTextContent("ended");
    expect(screen.getByTestId("chat-header-title")).not.toContainElement(screen.getByTestId("session-badge"));
    expect(
      screen.getByText("Session ended — a new message starts the next session")
    ).toBeInTheDocument();
  });

  it("an ended session's helpers line says 'no report' for a helper that never reported, never 'working'", () => {
    const spawn = {
      kind: "tool", uuid: "sp1", ts: "2026-08-15T10:01:00Z", name: "Agent", title: "Agent: x",
      detail: { description: "Scan the repo" }, toolUseId: "tu-sp1", result: "Async agent launched",
      status: "done", stats: null, sidechain: false,
      helpers: [{ id: "ag-sp1", name: null, agent: null, state: "working", durationMs: null }],
    } as TimelineChatEvent;
    mockUseChatStream.mockReturnValue(
      mkStream({ events: [spawn], session: { sessionId: "s1", live: false, startedAt: null, aliveness: "ended" } })
    );
    renderChatView();
    expect(screen.getByTestId("helper-line-label").textContent).toBe("1 helper · 1 no report");
  });

  it("a live session's helper without a report is still working", () => {
    const spawn = {
      kind: "tool", uuid: "sp1", ts: "2026-08-15T10:01:00Z", name: "Agent", title: "Agent: x",
      detail: { description: "Scan the repo" }, toolUseId: "tu-sp1", result: "Async agent launched",
      status: "done", stats: null, sidechain: false,
      helpers: [{ id: "ag-sp1", name: null, agent: null, state: "working", durationMs: null }],
    } as TimelineChatEvent;
    mockUseChatStream.mockReturnValue(mkStream({ events: [spawn] }));
    renderChatView();
    expect(screen.getByTestId("helper-line-label").textContent).toBe("1 helper · 1 working");
  });

  it('does NOT say "beendet" on a stale mtime alone (old backend)', () => {
    // The operator's actual complaint: `live: false` with no server aliveness
    // used to render the finished-session treatment at a running CLI.
    mockUseChatStream.mockReturnValue(
      mkStream({ session: { sessionId: "s1", live: false, startedAt: null } })
    );
    renderChatView();
    expect(screen.getByTestId("session-badge")).toHaveAttribute("data-aliveness", "idle");
    expect(screen.queryByText("ended")).not.toBeInTheDocument();
  });

  it('says "live" only while the chat works — "Bereit" in the status line means the quiet dot (r1 NICE-2)', () => {
    // Round-1 user test: right after a reply the header said "live" (transcript
    // written < 60 s ago) while the status line already said "Bereit"; seconds
    // later the same state showed the grey dot. One state, one sign.
    mockUseChatStream.mockReturnValue(
      mkStream({
        session: { sessionId: "s1", live: true, startedAt: null, aliveness: "active" },
        state: { kind: "state", status: "idle", prompt: null, aliveness: "active" },
      })
    );
    const { unmount } = renderChatView();
    expect(screen.getByTestId("session-badge")).toHaveAttribute("data-aliveness", "idle");
    expect(screen.getByTestId("session-badge")).not.toHaveTextContent("live");
    unmount();

    mockUseChatStream.mockReturnValue(
      mkStream({
        session: { sessionId: "s1", live: true, startedAt: null, aliveness: "active" },
        state: { kind: "state", status: "working", prompt: null, aliveness: "active" },
      })
    );
    renderChatView();
    expect(screen.getByTestId("session-badge")).toHaveAttribute("data-aliveness", "active");
    expect(screen.getByTestId("session-badge")).toHaveAttribute("aria-label", LIVE_LABEL);
  });

  it('says "live" while a task turn runs, though the chat transcript is quiet (round-4 t1 NICE-4)', () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        session: { sessionId: "s1", live: false, startedAt: null, aliveness: "idle" },
        state: { kind: "state", status: "task_working", prompt: null, aliveness: "idle" },
      })
    );
    renderChatView();
    expect(screen.getByTestId("session-badge")).toHaveAttribute("data-aliveness", "active");
    expect(screen.getByTestId("session-badge")).toHaveAttribute("aria-label", LIVE_LABEL);
  });

  it('opens with a neutral "Loading…" until the first state — never "check the terminal" (round-4 t1 NICE-2)', () => {
    vi.useFakeTimers();
    try {
      mockUseChatStream.mockReturnValue(mkStream({ state: null, connected: false }));
      renderChatView();
      expect(screen.getByTestId("status-label")).toHaveTextContent("Loading…");
      expect(screen.queryByText(/check the terminal/)).not.toBeInTheDocument();
      // A probe that never answers is a real unknown again after the grace.
      act(() => {
        vi.advanceTimersByTime(FIRST_STATE_GRACE_MS + 10);
      });
      expect(screen.getByTestId("status-label")).toHaveTextContent("Status unknown — check the terminal");
    } finally {
      vi.useRealTimers();
    }
  });

  it("follows the LIVE state frame over a stale history session (badge must not freeze)", () => {
    // Die Historien-Abfrage laedt bei Fokuswechsel nicht mehr neu (siehe
    // useChatStream), die Sonde im Backend laeuft aber weiter und schickt
    // jeden Wechsel als `state`-Frame — auch auf einem versteckten Tab. Ohne
    // diesen Vorrang stuende der Badge dort fuer immer auf dem letzten Stand.
    mockUseChatStream.mockReturnValue(
      mkStream({
        session: { sessionId: "s1", live: true, startedAt: null, aliveness: "active" },
        state: { kind: "state", status: "idle", prompt: null, aliveness: "ended" },
      })
    );
    renderChatView();
    expect(screen.getByTestId("session-badge")).toHaveAttribute("data-aliveness", "ended");
    expect(screen.getByTestId("session-badge")).toHaveTextContent("ended");
  });

  it("offers a Send (not a Stop) on an idle session — the morph follows the agent, not the session", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({ session: { sessionId: "s1", live: false, startedAt: null, aliveness: "idle" } })
    );
    renderChatView();
    // Per the operator's single-button ruling: Stop only appears while the agent
    // is mid-turn. An idle session offers the (disabled) Send instead.
    expect(screen.getByTestId("send-button")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stop" })).not.toBeInTheDocument();
  });

  it("removes both faces of the button once the session has genuinely ended", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({ session: { sessionId: "s1", live: false, startedAt: null, aliveness: "ended" } })
    );
    renderChatView();
    expect(screen.queryByRole("button", { name: "Stop" })).not.toBeInTheDocument();
    expect(screen.queryByTestId("send-button")).not.toBeInTheDocument();
  });

  // ── Chunked first paint ───────────────────────────────────────────────────

  it("mounts the tail of a long transcript first, then the rest", async () => {
    // 120 alternating messages -> 120 items, well past the window.
    const many = Array.from({ length: 120 }, (_, i) =>
      mkMsg({ uuid: `m${i}`, text: `Nachricht ${i}`, role: i % 2 === 0 ? "assistant" : "user" })
    );
    mockUseChatStream.mockReturnValue(mkStream({ events: many }));
    renderChatView();

    // First commit: the end of the conversation is on screen, the beginning is
    // not — that is what makes the page answer immediately on a long history.
    expect(screen.getByText("Nachricht 119")).toBeInTheDocument();
    expect(screen.queryByText("Nachricht 0")).not.toBeInTheDocument();

    // One frame later the remainder joins, without the reader losing the end.
    await waitFor(() => expect(screen.getByText("Nachricht 0")).toBeInTheDocument());
    expect(screen.getByText("Nachricht 119")).toBeInTheDocument();
  });

  it("does not defer anything when the transcript is short", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView();
    // Below the window the slice is a no-op — no reason to make a short
    // conversation arrive in two steps.
    expect(screen.getByText("Hallo!")).toBeInTheDocument();
  });

  // ── Loading / empty states ────────────────────────────────────────────────

  it("shows a skeleton shaped like the timeline while history loads", () => {
    mockUseChatStream.mockReturnValue(mkStream({ loading: true }));
    renderChatView();
    expect(screen.getByTestId("timeline-skeleton")).toBeInTheDocument();
    expect(screen.getByText("Loading transcript…")).toBeInTheDocument();
  });

  it("names both ways forward in the empty state instead of just reporting emptiness", () => {
    mockUseChatStream.mockReturnValue(mkStream({ loading: false }));
    renderChatView();
    expect(screen.getByText("No messages yet")).toBeInTheDocument();
    expect(screen.getByText(/Write the first message to Cody/)).toBeInTheDocument();
    expect(screen.queryByTestId("timeline-skeleton")).not.toBeInTheDocument();
  });

  it("drops the skeleton as soon as there is anything to render", () => {
    mockUseChatStream.mockReturnValue(mkStream({ loading: true, events: [MSG] }));
    renderChatView();
    expect(screen.queryByTestId("timeline-skeleton")).not.toBeInTheDocument();
    expect(screen.getByText("Hallo!")).toBeInTheDocument();
  });

  it("shows a neutral placeholder when no agent is selected", () => {
    mockUseChatStream.mockReturnValue(mkStream());
    render(
      <ChatView
        agent={null}
        hasTranscript={false}
        detailLevel="normal"
        onDetailLevelChange={noop}
        centerView="chat"
        onCenterViewChange={noop}
      />
    );
    expect(screen.getByText("Pick a chat in the sidebar.")).toBeInTheDocument();
  });

  // ══════════════════════════════════════════════════════════════════════════
  // Handy-Kopfzeile — mittiger Name, runde Knöpfe (19.08.2026)
  // ══════════════════════════════════════════════════════════════════════════


  describe("Desktop-Kopfzeile — Detailgrad im ⋯-Menü (ADR-099 E1)", () => {
    beforeEach(() => {
      mockUseChatStream.mockReturnValue(mkStream());
    });

    it("steht nicht mehr im Kopf; ⋯ öffnet ihn, die Stufen erst nach dem Klick", async () => {
      const user = userEvent.setup();
      renderChatView({ detailLevel: "normal" });
      expect(screen.queryByTestId("detail-level-trigger")).toBeNull();
      expect(screen.queryByRole("menuitemradio", { name: "Compact" })).toBeNull();
      const more = screen.getByTestId("chat-options-desktop");
      expect(more).toHaveAttribute("aria-label", "Chat options");
      expect(more).toHaveAttribute("aria-expanded", "false");
      await user.click(more);
      expect(more).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByRole("menu")).toHaveAccessibleName("Chat options");
      expect(screen.getByRole("group", { name: "Detail level" })).toBeInTheDocument();
    });

    it("meldet die Wahl und schliesst das Menü", async () => {
      const onDetailLevelChange = vi.fn();
      const user = userEvent.setup();
      renderChatView({ detailLevel: "normal", onDetailLevelChange });
      await user.click(screen.getByTestId("chat-options-desktop"));
      await user.click(screen.getByRole("menuitemradio", { name: "Verbose" }));
      expect(onDetailLevelChange).toHaveBeenCalledWith("verbose");
      expect(screen.queryByRole("menu")).toBeNull();
    });

    it("markiert die aktive Stufe fuer Vorleseprogramme", async () => {
      const user = userEvent.setup();
      renderChatView({ detailLevel: "compact" });
      await user.click(screen.getByTestId("chat-options-desktop"));
      expect(screen.getByRole("menuitemradio", { name: "Compact" })).toHaveAttribute("aria-checked", "true");
      expect(screen.getByRole("menuitemradio", { name: "Normal" })).toHaveAttribute("aria-checked", "false");
    });

    it("zeigt am ⋯ einen kleinen Punkt nur, wenn nicht Normal eingestellt ist", () => {
      const { unmount } = renderChatView({ detailLevel: "normal" });
      expect(screen.queryByTestId("detail-level-dot")).toBeNull();
      unmount();
      renderChatView({ detailLevel: "verbose" });
      expect(screen.getByTestId("detail-level-dot")).toBeInTheDocument();
      // The ⋯ says why it carries a dot.
      expect(screen.getByTestId("chat-options-desktop")).toHaveAttribute("title", "Detail level: Verbose");
    });

    it("schliesst mit Escape und Klick daneben", async () => {
      const user = userEvent.setup();
      renderChatView({});
      await user.click(screen.getByTestId("chat-options-desktop"));
      await user.keyboard("{Escape}");
      expect(screen.queryByRole("menu")).toBeNull();
      await user.click(screen.getByTestId("chat-options-desktop"));
      fireEvent.pointerDown(document.body);
      expect(screen.queryByRole("menu")).toBeNull();
    });

    it("gibt es im Terminal-Modus gar nicht", () => {
      // Der Detailgrad betrifft nur die geparste Chat-Ansicht — ein leeres
      // Menü wäre ein Knopf ohne Wirkung.
      renderChatView({ centerView: "terminal" });
      expect(screen.queryByTestId("chat-options-desktop")).toBeNull();
    });

    it("laesst Chat/Terminal sichtbar", () => {
      renderChatView({});
      expect(screen.getByRole("button", { name: "Terminal" })).toBeTruthy();
      expect(screen.getByRole("button", { name: "Chat" })).toBeTruthy();
    });
  });

  describe("Desktop-Kopfzeile — Änderungen und Browser (ADR-099)", () => {
    beforeEach(() => {
      mockUseChatStream.mockReturnValue(mkStream());
    });

    it("trägt die Panel-Knöpfe, wenn die Seite Panels anbietet", async () => {
      const onTogglePanel = vi.fn();
      const user = userEvent.setup();
      renderChatView({ activePanel: null, onTogglePanel });
      const header = screen.getByTestId("chat-header");
      const changes = screen.getByRole("button", { name: "Changes" });
      expect(header).toContainElement(changes);
      expect(changes).toHaveAttribute("aria-pressed", "false");
      await user.click(changes);
      expect(onTogglePanel).toHaveBeenCalledWith("diff");
    });

    it("zeigt das offene Panel gedrückt; erneuter Klick schliesst es", async () => {
      const onTogglePanel = vi.fn();
      const user = userEvent.setup();
      renderChatView({ activePanel: "browser", onTogglePanel });
      const browser = screen.getByRole("button", { name: "Browser" });
      expect(browser).toHaveAttribute("aria-pressed", "true");
      await user.click(browser);
      expect(onTogglePanel).toHaveBeenCalledWith(null);
    });

    it("ohne Panels (Kopf eines Aufrufers ohne Panel-Spalte) keine Knöpfe", () => {
      renderChatView({});
      expect(screen.queryByTestId("header-panel-buttons")).toBeNull();
    });
  });

  // Reine Rechenfunktion — hier prueft der Test WIRKUNG, nicht Klassennamen.
  // jsdom rechnet kein Layout, aber diese Zahlen entscheiden ueber die
  // Ueberdeckung, und sie sind ohne Browser pruefbar.
  describe("Handy: Home-Balken", () => {
    beforeEach(() => {
      mockUseChatStream.mockReturnValue(mkStream());
    });

    it("hält den Streifen auch im Terminal-Modus frei", () => {
      // Die Tab-Leiste trug `paddingBottom: env(safe-area-inset-bottom)`.
      // `mobileChromeless` nimmt sie weg, und der Ausgleich ging nur an den
      // Composer — im Terminal-Modus rendert ChatView aber gar keinen
      // Composer. Betrifft auch jeden Agenten ohne Transkript (Hermes/Jarvis
      // erzwingen Terminal ueber `canChat`): die unterste Zeile lag unter dem
      // Home-Balken.
      renderChatView({ centerView: "terminal" });
      const box = screen.getByTestId("terminal-safe-area");
      expect(box.className).toContain("pb-safe-bottom");
    });

    it("und `pb-safe-bottom` reserviert wirklich den Systemstreifen", () => {
      // Zweite Haelfte: ohne sie koennte die Klasse ein leerer Name sein.
      // Der Zuschlag muss auf `env(safe-area-inset-bottom)` liegen und nur
      // auf dem Handy gelten — auf dem Desktop gibt es keinen Home-Balken.
      const mobileBlock = GLOBALS_CSS.split("@media (max-width: 767px)")
        .find((chunk) => chunk.includes(".pb-safe-bottom"));
      expect(mobileBlock).toBeDefined();
      expect(mobileBlock).toMatch(/padding-bottom:\s*calc\(env\(safe-area-inset-bottom\)/);
    });
  });

  describe("Handy-Kopfzeile — Platz fuer den Titel", () => {
    const M = MOBILE_HEADER_METRICS;

    it("reserviert rechts so viel, wie die Knopfgruppe wirklich braucht", () => {
      // Vorher stand dort pauschal px-14 (56px). Im Browser gemessen
      // (390x844): die rechte Gruppe belegt mit dem Abzeichen "beendet"
      // 152px — die Aufgaben-Zeile lief 50px in sie hinein, und das Abzeichen
      // hat `relative z-10` samt deckendem Hintergrund, malte also ueber den
      // Namen.
      const r = headerSideReservation({ hasBack: true, badge: "ended" });
      expect(r.right).toBe(
        M.headerPaddingRight + M.control + M.gap + M.control + M.gap + M.badgeEnded
      );
      expect(r.right).toBe(152);
      expect(r.right).toBeGreaterThan(56);
    });

    it("gibt den Platz wieder frei: Punkte stehen am Namen, rechts nur noch \"beendet\"", () => {
      // ADR-099: "live" is a dot now, and like the idle dot it sits before the
      // name — the right group keeps only mic + ⋯ (+ the "ended" word).
      const ended = headerSideReservation({ hasBack: true, badge: "ended" });
      const live = headerSideReservation({ hasBack: true, badge: "live" });
      const dot = headerSideReservation({ hasBack: true, badge: "dot" });
      const none = headerSideReservation({ hasBack: true, badge: "none" });
      const bare = M.headerPaddingRight + M.control + M.gap + M.control;
      expect(none.right).toBe(bare);
      expect(dot.right).toBe(bare);
      expect(live.right).toBe(bare);
      expect(ended.right).toBeGreaterThan(live.right);
    });

    it("reserviert links nur, was der Zurück-Pfeil braucht", () => {
      expect(headerSideReservation({ hasBack: true, badge: "none" }).left).toBe(
        M.headerPaddingLeft + M.control
      );
      expect(headerSideReservation({ hasBack: false, badge: "none" }).left).toBe(
        M.headerPaddingLeft
      );
    });

    it("lässt auf einem 390px-Telefon im schlimmsten Fall noch Text übrig", () => {
      // Der schlimmste Fall ist "beendet" + Zurück-Pfeil. Bliebe hier nichts
      // uebrig, waere die Reservierung zwar ueberdeckungsfrei, aber nutzlos —
      // der Name waere auf ein Ellipsen-Zeichen zusammengeschnitten.
      const r = headerSideReservation({ hasBack: true, badge: "ended" });
      expect(390 - r.left - r.right).toBeGreaterThanOrEqual(180);
    });
  });

  // ACHTUNG, Reichweite dieser Gruppe: jsdom rechnet KEIN Layout. Was hier
  // steht, prueft den Aufbau — welche Klasse an welchem Element haengt, und
  // (wo es geht) dass die zugehoerige Regel in globals.css wirklich das tut,
  // was ihr Name verspricht. Was diese Tests NICHT sehen koennen: ob am Ende
  // etwas etwas anderes ueberdeckt, wie hoch der Kopf wirklich ist, oder ob
  // eine Kaskade eine Klasse aussticht.
  //
  // Genau dafuer gibt es zwei Ergaenzungen: die Gruppe "Platz fuer den Titel"
  // weiter oben prueft die Ueberdeckung als reine Rechenfunktion, und die
  // Zahlen darin sind in Chromium (390x844) nachgemessen und in den Kommentaren
  // festgehalten. Wer hier etwas Sichtbares aendert, misst nach — gruene Tests
  // in dieser Gruppe sind kein Beweis fuer das Aussehen.
  describe("Handy-Kopfzeile — Aufbau (kein Layout-Beweis)", () => {
    beforeEach(() => {
      mockUseChatStream.mockReturnValue(mkStream());
    });

    // Variant C: the title sits left next to the drawer icon, in the flow,
    // with one muted subline under it (it was centred and absolute before).
    it("legt Titel und Unterzeile links neben das Schubladen-Symbol", () => {
      mockUseChatStream.mockReturnValue(mkStream({ state: { kind: "state", status: "idle", prompt: null } }));
      renderChatView({ onBack: vi.fn() });
      const title = screen.getByTestId("chat-header-title");
      expect(title.className).not.toContain("absolute");
      expect(title.className).toContain("flex-1");
      expect(title.className).toContain("flex-col");
      expect(title.previousElementSibling).toBe(screen.getByTestId("drawer-button"));
      expect(within(title).getByTestId("chat-header-subline")).toBeInTheDocument();
    });

    it("hält oben den Notch frei, weil keine App-Leiste mehr darüber liegt", () => {
      renderChatView({ onBack: vi.fn() });
      const header = screen.getByTestId("chat-header");
      expect(header.className).toContain("pt-safe-top");
      // Zweite Haelfte, sonst prueft der Test nur, dass eine Zeichenkette in
      // einem Attribut steht: die Klasse muss es in globals.css auch geben,
      // sie muss auf `env(safe-area-inset-top)` liegen, und sie darf nur
      // unterhalb von md gelten (ueber md gibt es keinen Notch).
      const mobileBlock = GLOBALS_CSS.split("@media (max-width: 767px)")
        .find((chunk) => chunk.includes(".pt-safe-top"));
      expect(mobileBlock).toBeDefined();
      expect(mobileBlock).toMatch(/padding-top:\s*calc\(env\(safe-area-inset-top\)/);
      // At least 1rem below the status bar: iOS fades content right under
      // it, and with 6px the name read grey (operator, 02.11.2026).
      const gap = mobileBlock!.match(/\.pt-safe-top\s*\{\s*padding-top:\s*calc\(env\(safe-area-inset-top\)\s*\+\s*([\d.]+)rem\)/);
      expect(gap).not.toBeNull();
      expect(parseFloat(gap![1])).toBeGreaterThanOrEqual(1);
    });

    it("malt die eigene Fläche deckend und mit, nicht neben, dem Notch-Streifen", () => {
      // Operator-Befund 19.09.2026 („header ist immer noch halbe
      // transparent"): der Kopf trug gar keine eigene Flaeche, sichtbar war
      // nur der Grund von `chat-column` — und den Streifen, den `pt-safe-top`
      // freihaelt, malte der Plattform-Backdrop durch den transparenten Kopf
      // hindurch.
      //
      // Der Test prueft deshalb BEIDES zusammen: die Flaeche sitzt auf
      // DEMSELBEN Element wie `pt-safe-top` (Polsterung liegt innerhalb der
      // Hintergrundbox — waere sie auf einem Nachbarelement, bliebe der
      // Streifen offen), und sie ist ein Theme-Token, kein Farbwert.
      renderChatView({ onBack: vi.fn() });
      const header = screen.getByTestId("chat-header");
      expect(header.className).toContain("pt-safe-top");
      expect(header.className).toContain("bg-[var(--color-bg-surface)]");
      // Kein Inline-Stil: der schluege jede Klasse und damit spaetere
      // md-Varianten (dieselbe Falle wie beim Titel-Block).
      expect(header.style.backgroundColor).toBe("");
      // Zweite Haelfte: das Token muss es in globals.css auch geben, sonst
      // waere die Klasse ein wirkungsloser Name. `.bg-surface` ist die
      // Kurzform, die Utility oben die im Chat benutzte.
      expect(GLOBALS_CSS).toMatch(/--color-bg-surface:\s*#/);
      expect(GLOBALS_CSS).toMatch(/\.bg-surface\s*\{\s*background-color:\s*var\(--color-bg-surface\)/);
    });

    it("gibt Optionen eine runde Form", () => {
      renderChatView({ onBack: vi.fn() });
      // Der Kreis ist das SICHTBARE Element im Knopf, nicht der Knopf selbst —
      // der ist die (groessere, unsichtbare) Trefferflaeche, siehe unten.
      expect(circleOf("Chat options").className).toContain("rounded-full");
    });

    it("gibt beiden Knöpfen eine Trefferfläche von mindestens 44px", () => {
      // DESIGN.md („Mobile-Disziplin: Touch-Targets ≥44px", WCAG 2.5.5). Beim
      // Umbau auf runde Knoepfe waren beide auf 36px geschrumpft — das ist die
      // taegliche Bedienung des Betreibers auf dem Telefon.
      // Der sichtbare Kreis darf klein bleiben (36px), die Trefferflaeche des
      // <button> nicht: `min-w-touch`/`min-h-touch` sind die WCAG-Utilities
      // aus globals.css, der Kreis liegt als Kind mittig darin.
      renderChatView({ onBack: vi.fn() });
      const btn = phoneLabeled("Chat options");
      expect(btn.className).toContain("min-w-touch");
      expect(btn.className).toContain("min-h-touch");
      // Zweite Haelfte der Zusicherung: die Utility muss auch wirklich 44px
      // sein. Ohne diese Zeile koennte jemand `.min-h-touch` auf 36px setzen
      // und alle Klassen-Pruefungen blieben gruen.
      expect(GLOBALS_CSS).toMatch(/\.min-h-touch\s*\{\s*min-height:\s*44px/);
      expect(GLOBALS_CSS).toMatch(/\.min-w-touch\s*\{\s*min-width:\s*44px/);
    });

    it("macht den Kopf durch die grössere Trefferfläche nicht höher", () => {
      // Die 44px ragen ueber `-m-1` (je 4px) in die Polsterung der Kopfzeile
      // hinein: Aussenmass bleibt 36px, der Kopf also
      // safe + 16px + 36px + 6px + 1px Linie = safe + 3.6875rem.
      // Genau diesen Wert fuehrt --mobile-chat-topbar-h, und daran haengen die
      // Handy-Blaetter (Optionen/Kontext) ihre Oberkante. Waere der Kopf
      // gewachsen, bliebe unter dem Blatt ein Streifen Gespraech stehen.
      renderChatView({ onBack: vi.fn() });
      // Both 44-px buttons reach into the header's padding — the drawer icon
      // (w-11 h-11, ChatDrawer.tsx) as much as the options button.
      expect(phoneLabeled("Chat options").className).toContain("-m-1");
      expect(screen.getByTestId("drawer-button").className).toContain("-m-1");
      expect(GLOBALS_CSS).toContain(
        "--mobile-chat-topbar-h: calc(env(safe-area-inset-top) + 3.6875rem)"
      );
    });

    it("zentriert den Namen NUR auf dem Handy, nicht auf dem Desktop", () => {
      // Operator-Befund 19.08.2026 (Screenshot): auf dem Desktop stand "Boss"
      // weiterhin mittig. Der Test prueft jetzt den MECHANISMUS, der die
      // Zentrierung wirklich traegt: auf dem Handy ist der Block eine Spalte
      // mit `items-center`, ab md eine Zeile mit `md:items-baseline`.
      //
      // Frueher stand hier `justify-center`. Das war eine tote Klasse — im
      // Browser nachgemessen (390x844): mit und ohne sie sitzt der Name bei
      // exakt x=120.4/w=149.2. Der Block ist `absolute` ohne `top`/`bottom`,
      // seine Hoehe ergibt sich aus dem Inhalt, es gibt nichts zu verteilen.
      // Der Test waere also rot geworden, sobald jemand richtig aufgeraeumt
      // haette.
      renderChatView({ onBack: vi.fn() });
      const title = screen.getByTestId("chat-header-title");
      // Phone: a column (title over subline); desktop: one baseline row.
      expect(title.className).toContain("flex-col");
      expect(title.className).toContain("md:flex-row");
      expect(title.className).toContain("md:items-baseline");
      expect(title.className).not.toContain("items-center");
    });

    // Variant C: the header carries only drawer icon, title and ⋯. Voice in a
    // chat is the composer's live-voice mic (ADR-102); the assistant's mic
    // stays in the app bar of every other page.
    it("trägt kein Sprach-Mikro mehr im Kopf", () => {
      renderChatView({ onBack: vi.fn() });
      expect(within(screen.getByTestId("chat-header")).queryByLabelText("Start voice assistant")).toBeNull();
    });

    it("zeigt die laufende Aufgabe als Zeile unter dem Kopf, nicht im Titel", () => {
      renderChatView({ onBack: vi.fn(), workingOn: { taskId: "t-1", title: "Login reparieren" } });
      const title = screen.getByTestId("chat-header-title");
      expect(title.textContent).not.toContain("Login reparieren");
      expect(screen.getByTestId("chat-working-on")).toHaveTextContent("Login reparieren");
    });
  });

});

/**
 * Headless-Chat (ACP-Agenten, Spec docs/specs/chat-over-acp.md).
 *
 * Bei `headless_chat` ist der Chat die einzige Oberflaeche: der zweite
 * Konsolen-Tab zeigt eine TUI, die den Auftrag gar nicht faehrt. Der Umschalter
 * verschwindet darum — der Tiefenlink `?view=terminal` bleibt.
 */
describe("ChatView — headless chat", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    navMock.params = new URLSearchParams();
  });

  // Operator pictures 18.11.2026 (also on main): a stop square next to
  // "Ready". ACP reports its own turn state, so idle is known there.
  it("an idle headless (ACP) host agent offers Send, not Stop", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG], state: { kind: "state", status: "idle", prompt: null } }));
    renderChatView({ agent: mkAgent({ headless_chat: true, agent_runtime: "host" }) });
    expect(screen.queryByTestId("stop-button-prominent")).toBeNull();
  });

  it("a working headless agent still offers Stop", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG], state: { kind: "state", status: "working", prompt: null } }));
    renderChatView({ agent: mkAgent({ headless_chat: true, agent_runtime: "host" }) });
    expect(screen.getByTestId("stop-button-prominent")).toHaveAttribute("data-reason", "working");
  });

  it("renders no Chat/Terminal toggle for a headless agent", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView({ agent: mkAgent({ headless_chat: true }) });

    expect(screen.queryByRole("button", { name: "Terminal" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Chat" })).not.toBeInTheDocument();
    expect(screen.getByText("Hallo!")).toBeInTheDocument();
  });

  // Sabotage-Probe: ohne das Merkmal muss der Umschalter unveraendert dastehen.
  it("still renders the toggle for a non-headless agent", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView({ agent: mkAgent({ headless_chat: false }) });

    expect(screen.getByRole("button", { name: "Terminal" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Chat" })).toBeInTheDocument();
  });

  it("forces the chat view for a headless agent even when the stored view says terminal", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView({ agent: mkAgent({ headless_chat: true }), centerView: "terminal" });

    expect(screen.queryByTestId("terminal-panel-stub")).not.toBeInTheDocument();
    expect(screen.getByText("Hallo!")).toBeInTheDocument();
  });

  it("?view=terminal still opens the terminal for a headless agent", () => {
    navMock.params = new URLSearchParams("view=terminal");
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView({ agent: mkAgent({ headless_chat: true }), centerView: "chat" });

    expect(screen.getByTestId("terminal-panel-stub")).toBeInTheDocument();
    expect(screen.queryByText("Hallo!")).not.toBeInTheDocument();
  });

  it("a headless agent without a transcript still falls back to the terminal", () => {
    mockUseChatStream.mockReturnValue(mkStream());
    renderChatView({ agent: mkAgent({ headless_chat: true }), hasTranscript: false });

    expect(screen.getByTestId("terminal-panel-stub")).toBeInTheDocument();
  });
});

describe("Naht: Preview-Tick baut die Zeitachse nicht neu (echtes Modul, echte Komponente)", () => {
  /* PR #595 Nacharbeit. Der Vorschau-Tick (alle 0.3 s ein replace-me-Event)
     erzeugt ein neues stream-Objekt, veraendert `events` aber nicht. Der
     Springen-Fix memoisiert filter + buildTimelineItems in ChatView; dieser
     Test prueft ueber die Modul-Naht die echte Folge: ChatView rendert neu,
     aber buildTimelineItems wird NICHT erneut aufgerufen. Faellt der
     useMemo-Fix aus, laeuft die Gruppierung bei jedem Tick — der Test wird
     rot. Der erste Aufruf beim Mount zaehlt alsBaseline. */
  const chatElement = () => (
    <ChatView
      agent={mkAgent()}
      hasTranscript
      detailLevel="normal"
      onDetailLevelChange={noop}
      centerView="chat"
      onCenterViewChange={noop}
    />
  );

  it("ruft buildTimelineItems bei 5 Preview-Ticks NICHT erneut auf", () => {
    const events: TimelineChatEvent[] = [MSG, TOOL, THINKING];
    const preview = (text: string): PreviewEvent =>
      ({ kind: "preview", uuid: null, ts: "2026-09-10T00:00:00Z", text, source: "acp" });
    mockUseChatStream.mockReturnValue(mkStream({ events, preview: preview("Zeile 1") }));
    const { rerender } = renderChatView();
    expect(timelineCalls.build).toBeGreaterThan(0);

    const before = timelineCalls.build;
    for (let tick = 2; tick <= 6; tick++) {
      mockUseChatStream.mockReturnValue(
        mkStream({ events, preview: preview(`Zeile 1\nZeile ${tick}`) })
      );
      rerender(chatElement());
    }

    expect(timelineCalls.build).toBe(before);
  });

  /* Korrektheits-Kontrolle: aendert sich `events` wirklich (neues Ereignis),
     MUSS neu gruppiert werden — der Test darf nicht trivial-gruen stehen. */
  it("gruppiert neu, wenn sich events wirklich aendern", () => {
    const events: TimelineChatEvent[] = [MSG];
    mockUseChatStream.mockReturnValue(mkStream({ events }));
    const { rerender } = renderChatView();

    const before = timelineCalls.build;
    mockUseChatStream.mockReturnValue(mkStream({ events: [...events, TOOL] }));
    rerender(chatElement());

    expect(timelineCalls.build).toBeGreaterThan(before);
  });
});

// ── S1-R7: "Send again" on a chat error card ───────────────────────────────
// Bauplan S1-Rest §9: the button travels the composer's own send path (echo
// + deliver, never a second one), and only the NEWEST error card that holds
// the operator's text offers it — and only while nothing has been sent after
// it. Otherwise a reload of the page would offer an old card a second time.
function mkErrorCard(
  uuid: string,
  retryText: string | null,
  code = "turn_interrupted",
  ts = "2026-10-20T10:00:00Z",
): MessageEvent {
  return {
    kind: "message",
    uuid,
    ts,
    role: "teammate",
    teammate: "chat_error",
    text: "The chat restarted while a reply was running — nothing was resent automatically.",
    model: null,
    sidechain: false,
    source: { kind: "error", title: "chat_error" },
    error: { code, detail: "turn 4", retryText },
  };
}

/** The same element on every call, so a test can re-render ONE mounted view. */
function chatViewEl(
  agent: AgentWithState,
  overrides: Partial<React.ComponentProps<typeof ChatView>> = {},
) {
  return (
    <ChatView
      agent={agent}
      hasTranscript
      detailLevel="normal"
      onDetailLevelChange={noop}
      centerView="chat"
      onCenterViewChange={noop}
      {...overrides}
    />
  );
}

describe("ChatView — Nochmal senden (S1-R7)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    navMock.params = new URLSearchParams();
    setRole("admin");
  });

  it("[2] the card's button sends through the composer's path: echo first, then exactly one request with the exact text", () => {
    const echoSent = vi.fn();
    vi.mocked(api.chat.sendText).mockResolvedValue(undefined);
    mockUseChatStream.mockReturnValue(
      mkStream({
        echoSent,
        state: { kind: "state", status: "idle", prompt: null },
        events: [mkMsg({ role: "user", text: "Zähle bis 20" }), mkErrorCard("e1", "Zähle bis 20")],
      })
    );
    renderChatView({ agent: mkAgent({ headless_chat: true }) });

    const button = screen.getByTestId("chat-error-resend");
    fireEvent.click(button);
    fireEvent.click(button);

    expect(echoSent).toHaveBeenCalledTimes(1);
    expect(echoSent).toHaveBeenCalledWith("Zähle bis 20", false);
    expect(api.chat.sendText).toHaveBeenCalledTimes(1);
    expect(api.chat.sendText).toHaveBeenCalledWith("agent-1", "Zähle bis 20");
  });

  it("[3] offers only the newest card with a text, and none once the operator wrote after it or a send is on its way", () => {
    const older = mkErrorCard("e-old", "first try");
    const newer = mkErrorCard("e-new", "second try");

    // Newest card with a text, nothing after it -> exactly that card.
    mockUseChatStream.mockReturnValue(mkStream({ events: [older, mkMsg({ role: "assistant" }), newer] }));
    const { unmount } = renderChatView({ agent: mkAgent({ headless_chat: true }) });
    expect(screen.getAllByTestId("chat-error-resend")).toHaveLength(1);
    expect(screen.getAllByTestId("chat-error-card")[1]).toContainElement(screen.getByTestId("chat-error-resend"));
    unmount();

    // The operator wrote after the card -> no button anywhere.
    mockUseChatStream.mockReturnValue(
      mkStream({ events: [older, newer, mkMsg({ role: "user", text: "next", ts: "2026-10-20T10:01:00Z" })] })
    );
    const second = renderChatView({ agent: mkAgent({ headless_chat: true }) });
    expect(screen.queryByTestId("chat-error-resend")).not.toBeInTheDocument();
    second.unmount();

    // A send went out AFTER the card showed up (open echo) -> no button either.
    const agent = mkAgent({ headless_chat: true });
    mockUseChatStream.mockReturnValue(mkStream({ events: [older, newer] }));
    const third = render(chatViewEl(agent));
    expect(screen.getByTestId("chat-error-resend")).toBeInTheDocument();
    mockUseChatStream.mockReturnValue(
      mkStream({
        events: [older, newer],
        pendingEchoes: [{ id: "echo-1", text: "x", sentAt: Date.now(), status: "pending" }],
      })
    );
    third.rerender(chatViewEl(agent));
    expect(screen.queryByTestId("chat-error-resend")).not.toBeInTheDocument();
  });

  it("an echo a restart orphaned BEFORE the card arrived does not hide the button (queued follow-up, then queue_lost)", () => {
    // Critic finding: the queued follow-up B dies with the old daemon. Its echo
    // goes queued -> pending -> unconfirmed and is never retired — it was sent
    // before the card, so it says nothing about the card.
    const agent = mkAgent({ headless_chat: true });
    const userA = mkMsg({ role: "user", text: "count to 20", ts: "2026-10-20T09:59:00Z" });
    const orphan = { id: "echo-7", text: "and then the tests", sentAt: Date.now() - 60_000, status: "queued" as const };
    mockUseChatStream.mockReturnValue(mkStream({ events: [userA], pendingEchoes: [orphan] }));
    const view = render(chatViewEl(agent));
    expect(screen.queryByTestId("chat-error-resend")).not.toBeInTheDocument();

    const queueLost = mkErrorCard("e-lost", null, "queue_lost", "2026-10-20T10:00:01Z");
    mockUseChatStream.mockReturnValue(
      mkStream({
        events: [userA, mkErrorCard("e-int", "count to 20"), queueLost],
        pendingEchoes: [{ ...orphan, status: "unconfirmed" }],
      })
    );
    view.rerender(chatViewEl(agent));

    const cards = screen.getAllByTestId("chat-error-card");
    expect(cards[0]).toContainElement(screen.getByTestId("chat-error-resend"));
  });

  it("decides by transcript time, not array position: an older card re-seeded after a newer operator line is not offered", () => {
    // A reconnect re-seed appends the rows the live stream missed at the END.
    mockUseChatStream.mockReturnValue(
      mkStream({
        events: [
          mkMsg({ role: "user", text: "first", ts: "2026-10-20T10:00:00Z" }),
          mkMsg({ role: "user", text: "second", ts: "2026-10-20T10:05:00Z" }),
          mkErrorCard("c1", "first", "turn_interrupted", "2026-10-20T10:01:00Z"),
        ],
      })
    );
    renderChatView({ agent: mkAgent({ headless_chat: true }) });

    expect(screen.getByTestId("chat-error-card")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-error-resend")).not.toBeInTheDocument();
  });

  it("offers the card that is newest in time even when an older one was appended after it", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        events: [
          mkMsg({ role: "user", text: "first", ts: "2026-10-20T10:00:00Z" }),
          mkErrorCard("c2", "second", "model_unreachable", "2026-10-20T10:06:00Z"),
          mkErrorCard("c1", "first", "turn_interrupted", "2026-10-20T10:01:00Z"),
        ],
      })
    );
    renderChatView({ agent: mkAgent({ headless_chat: true }) });

    expect(screen.getAllByTestId("chat-error-resend")).toHaveLength(1);
    expect(screen.getAllByTestId("chat-error-card")[0]).toContainElement(screen.getByTestId("chat-error-resend"));
  });

  it("offers nothing in an ended session — the composer cannot send there", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({
        events: [mkErrorCard("e1", "again")],
        session: { sessionId: "s1", live: false, startedAt: null, aliveness: "ended" },
      })
    );
    renderChatView({ agent: mkAgent({ headless_chat: true }) });

    expect(screen.getByTestId("chat-error-card")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-error-resend")).not.toBeInTheDocument();
  });

  it("offers nothing in a head's transcript, even while the agent row is still set", () => {
    const headHook = vi.mocked(useHeadTranscript);
    const quiet = headHook.getMockImplementation();
    headHook.mockImplementation(
      () => mkStream({ events: [mkErrorCard("e1", "again")] }) as unknown as ReturnType<typeof useHeadTranscript>
    );
    try {
      mockUseChatStream.mockReturnValue(mkStream({ events: [], session: null }));
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
      render(
        <QueryClientProvider client={qc}>
          {chatViewEl(mkAgent({ headless_chat: true }), { head: mkRun({ state: "running" }) })}
        </QueryClientProvider>
      );

      expect(screen.getByTestId("chat-error-card")).toBeInTheDocument();
      expect(screen.queryByTestId("chat-error-resend")).not.toBeInTheDocument();
    } finally {
      if (quiet) headHook.mockImplementation(quiet);
    }
  });

  it("a newer card WITHOUT a text does not hide the offer of the newest card that has one", () => {
    mockUseChatStream.mockReturnValue(
      mkStream({ events: [mkErrorCard("e-text", "please again"), mkErrorCard("e-none", null, "session_reset")] })
    );
    renderChatView({ agent: mkAgent({ headless_chat: true }) });

    const cards = screen.getAllByTestId("chat-error-card");
    expect(cards[0]).toContainElement(screen.getByTestId("chat-error-resend"));
  });

  it("offers nothing to a viewer — sending is admin-only", () => {
    setRole("viewer");
    mockUseChatStream.mockReturnValue(mkStream({ events: [mkErrorCard("e1", "again")] }));
    renderChatView({ agent: mkAgent({ headless_chat: true }) });

    expect(screen.getByTestId("chat-error-card")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-error-resend")).not.toBeInTheDocument();
  });
});

describe("ChatView — non-admin (session input is admin-only)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    navMock.params = new URLSearchParams();
  });

  it("a viewer sees the transcript but no composer — a hint instead", () => {
    setRole("viewer");
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView();
    expect(screen.getByText("Hallo!")).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Message the agent…")).not.toBeInTheDocument();
    expect(screen.getByText(/only admins can type into a live session/i)).toBeInTheDocument();
  });

  it("an operator gets no approval buttons either (answering sends keys)", () => {
    setRole("operator");
    mockUseChatStream.mockReturnValue(
      mkStream({
        state: {
          kind: "state",
          status: "permission_prompt",
          prompt: { question: "Datei löschen?", options: [{ key: "y", label: "Ja" }] },
        },
      })
    );
    renderChatView();
    expect(screen.queryByText("Datei löschen?")).not.toBeInTheDocument();
    expect(api.chat.sendKeys).not.toHaveBeenCalled();
  });

  it("an admin still gets the composer", () => {
    setRole("admin");
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView();
    expect(screen.getByPlaceholderText("Message the agent…")).toBeInTheDocument();
    expect(screen.queryByTestId("admin-only-notice")).not.toBeInTheDocument();
  });
});

// Operator 02.10.2026: on the phone the chat had the header (back · title · ⋯)
// AND the bottom action bar (Back · Reply · More) from #726 — one header only,
// like the Claude Code phone app.
describe("ChatView — one header on the phone", () => {
  it("renders no bottom action bar when a back handler is given", () => {
    const { container } = renderChatView({ onBack: noop });
    expect(container.querySelector("[data-testid='detail-action-bar']")).toBeNull();
    expect(screen.queryByRole("button", { name: /^reply$|antworten/i })).toBeNull();
    // Variant C: no back button at all — the drawer icon replaced it.
    expect(screen.queryAllByRole("button", { name: /back|zurück/i })).toEqual([]);
  });
});

describe("ChatView — talking across harnesses (ADR-100 2d)", () => {
  afterEach(() => {
    directoryMock.data = undefined;
  });

  it("the ⋯ menu says how many are reachable and opens the directory sheet (moved out of the header)", () => {
    directoryMock.data = {
      warming_up: false,
      sessions: [
        { address: "lead", kind: "agent", label: "Lead", harness: "omp", machine: null, alive: "yes",
          listening: true, busy: false, accept: "accept", task: null, last_seen: null },
        { address: "helper", kind: "agent", label: "Helper", harness: "omp", machine: null, alive: "yes",
          listening: false, busy: false, accept: "accept", task: null, last_seen: null },
      ],
    };
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView();
    expect(screen.queryByTestId("reachable-button")).toBeNull();
    expect(screen.getByTestId("chat-header-title")).not.toHaveTextContent("reachable");
    fireEvent.click(screen.getByTestId("chat-options-desktop"));
    const btn = screen.getByTestId("menu-reachable");
    expect(btn).toHaveTextContent("1 reachable");
    expect(screen.queryByTestId("directory-sheet")).toBeNull();
    fireEvent.click(btn);
    expect(screen.getByTestId("directory-sheet")).toBeInTheDocument();
    expect(screen.getAllByTestId("directory-row")).toHaveLength(2);
  });

  it("no directory (loading, or not allowed): no reachable row in the ⋯ menu", () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView();
    fireEvent.click(screen.getByTestId("chat-options-desktop"));
    expect(screen.queryByTestId("menu-reachable")).toBeNull();
  });

  it("the phone's options sheet carries the reachable row too", () => {
    directoryMock.data = {
      warming_up: false,
      sessions: [
        { address: "lead", kind: "agent", label: "Lead", harness: "omp", machine: null, alive: "yes",
          listening: true, busy: false, accept: "accept", task: null, last_seen: null },
      ],
    };
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG] }));
    renderChatView({ onBack: noop });
    fireEvent.click(phoneLabeled("Chat options"));
    const row = screen.getByTestId("sheet-reachable");
    expect(row).toHaveTextContent("1 reachable");
    fireEvent.click(row);
    expect(screen.getByTestId("directory-sheet")).toBeInTheDocument();
  });

  it("an `mc send` tool call renders as a send card, not a tool row", () => {
    const send = {
      kind: "tool" as const, uuid: "s1", ts: "2026-10-12T09:00:01.000Z", name: "Bash",
      title: "mc send worker", detail: { command: 'mc send worker "Is box one free?"' },
      toolUseId: "tu-send", result: "sent to worker · next_rest", status: "done" as const,
      stats: null, sidechain: false,
    };
    mockUseChatStream.mockReturnValue(mkStream({ events: [MSG, send] }));
    renderChatView();
    const card = screen.getByTestId("send-card");
    expect(card).toHaveTextContent("worker");
    expect(card).toHaveTextContent("Is box one free?");
    expect(card).toHaveTextContent("info only");
    expect(screen.queryByText("mc send worker")).toBeNull();
  });
});

describe("ChatView — quote a reply into the composer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setRole("admin");
  });

  it("puts the quoted reply into the draft without sending", async () => {
    mockUseChatStream.mockReturnValue(mkStream({ events: [mkMsg({ text: "Plan is ready" })] }));
    const user = userEvent.setup();
    renderChatView();

    await user.type(screen.getByPlaceholderText("Message the agent…"), "Thanks");
    await user.click(screen.getByTestId("quote-reply"));

    expect(screen.getByPlaceholderText("Message the agent…")).toHaveValue("Thanks\n\n> Plan is ready\n\n");
    expect(api.chat.sendText).not.toHaveBeenCalled();
  });

  it("offers no quote where the composer cannot send", () => {
    setRole("viewer");
    mockUseChatStream.mockReturnValue(mkStream({ events: [mkMsg({ text: "Plan is ready" })] }));
    renderChatView();
    expect(screen.getByText("Plan is ready")).toBeInTheDocument();
    expect(screen.queryByTestId("quote-reply")).toBeNull();
  });
});
