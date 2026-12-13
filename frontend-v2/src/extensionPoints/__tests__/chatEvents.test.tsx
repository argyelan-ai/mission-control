/**
 * `chat.event` (ADR-107 §3, PR E1 of ADR-113): how a chat event kind is
 * handled and drawn in the chat stream is one registry. A kind with an entry
 * becomes a timeline row and is drawn by its entry; a kind without one is
 * dropped by the stream reducer, as before. The one new entry, `card`, hands
 * a `kind = "card"` row to the `chat.card` registry (ADR-113 §2).
 *
 * Nothing writes card rows yet (PR W): every card here is a fixture.
 *
 * Sabotage probes: let the reducer's `default` ignore the registry (or drop
 * the `card` entry) → the card cases go red; give ChatView its own switch over
 * `ev.kind` again → the "one way in" cases go red.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { FlaskConical } from "lucide-react";
import {
  CHAT_EVENTS_OPEN_TO_EXTENSIONS,
  chatEvents,
  isTimelineKind,
  renderChatEvent,
  type ChatEventContext,
  type ChatEventEntry,
} from "../chatEvents";
import { chatCards, type ChatCardEntry } from "../chatCards";
import { buildingBlock } from "../buildingBlocks";
import { chatReducer, createInitialChatState } from "@/hooks/useChatStream";
import { filterByDetailLevel } from "@/components/chat/detailLevelFilter";
import type { CardEvent, ChatEvent, MessageEvent, TimelineChatEvent } from "@/lib/chatTypes";

const cleanups: (() => void)[] = [];
afterEach(() => {
  while (cleanups.length) cleanups.pop()!();
});

function dummyEvent(id: string, extra: Partial<ChatEventEntry> = {}) {
  cleanups.push(
    chatEvents.register({
      id,
      buildingBlock: "core",
      label: { key: `test.missing.${id}`, fallback: `Dummy ${id}` },
      icon: FlaskConical,
      render: ({ ev }) => <div data-testid={`dummy-event-${id}`}>{ev.uuid}</div>,
      ...extra,
    }),
  );
}

function dummyCard(id: string, extra: Partial<ChatCardEntry> = {}) {
  cleanups.push(
    chatCards.register({
      id,
      buildingBlock: "core",
      label: { key: `test.missing.${id}`, fallback: `Dummy ${id}` },
      icon: FlaskConical,
      data: "inline",
      render: ({ ev, card }) => (
        <div data-testid={`dummy-card-${id}`} data-ref={card?.ref ?? ""}>
          {ev.uuid}
        </div>
      ),
      ...extra,
    }),
  );
}

/** A `kind = "card"` row as the record would hand it over (ADR-113 §1). */
function card(over: Partial<CardEvent> = {}): CardEvent {
  return {
    kind: "card",
    uuid: "c1",
    ts: "2026-12-13T10:00:00Z",
    cardKind: "run",
    ref: "00000000-0000-0000-0000-000000000001",
    origin: { by: "mc", at: "2026-12-13T10:00:00Z" },
    v: 1,
    ...over,
  };
}

function message(over: Partial<MessageEvent> = {}): MessageEvent {
  return {
    kind: "message",
    uuid: "m1",
    ts: "2026-12-13T09:59:00Z",
    role: "assistant",
    text: "the answer",
    model: null,
    sidechain: false,
    ...over,
  };
}

const reduce = (events: ChatEvent[]) => events.reduce(chatReducer, createInitialChatState());

function ctx(ev: TimelineChatEvent, over: Partial<ChatEventContext> = {}): ChatEventContext {
  return {
    ev,
    detailLevel: "normal",
    showModel: false,
    live: false,
    flash: false,
    elicitationResults: {},
    answerAgentId: null,
    chatId: null,
    ...over,
  };
}

describe("chat.event built-ins", () => {
  it("are the timeline kinds of the old switches plus `card`, all built in", () => {
    expect(chatEvents.id).toBe("chat.event");
    expect(chatEvents.all().map((e) => e.id)).toEqual([
      "message",
      "tool",
      "thinking",
      "command",
      "notification",
      "elicitation",
      "card",
    ]);
    for (const e of chatEvents.all()) expect(buildingBlock(e.buildingBlock)?.source).toBe("builtin");
  });

  it("side slots and signals are no rows: no entry for them", () => {
    for (const kind of ["state", "usage", "preview", "tool_output", "todo", "session_changed", "elicitation_result", "mode", "switch"]) {
      expect(isTimelineKind(kind), kind).toBe(false);
    }
  });

  it("is closed to foreign building blocks", () => {
    expect(CHAT_EVENTS_OPEN_TO_EXTENSIONS).toBe(false);
  });
});

describe("the stream reducer asks the registry", () => {
  it("a card row is no longer dropped: it enters the timeline", () => {
    const s = reduce([message(), card()]);
    expect(s.events.map((e) => e.kind)).toEqual(["message", "card"]);
  });

  it("the same card twice stays one row (first write wins, like every non-tool row)", () => {
    const s = reduce([card(), card({ cardKind: "other" })]);
    expect(s.events).toHaveLength(1);
    expect((s.events[0] as CardEvent).cardKind).toBe("run");
  });

  it("a kind without an entry is still dropped", () => {
    const s = reduce([message(), { kind: "no-such-kind", uuid: "x", ts: "t" } as unknown as ChatEvent]);
    expect(s.events.map((e) => e.kind)).toEqual(["message"]);
  });

  it("a switch row of the record is still dropped (useChatSwitch lays it in)", () => {
    const s = reduce([{ kind: "switch", uuid: "s1", ts: "t", status: "done" } as unknown as ChatEvent]);
    expect(s.events).toEqual([]);
  });

  it("a dummy entry makes its kind a row", () => {
    dummyEvent("dummy-kind");
    const s = reduce([{ kind: "dummy-kind", uuid: "d1", ts: "t" } as unknown as ChatEvent]);
    expect(s.events.map((e) => e.uuid)).toEqual(["d1"]);
  });

  it("command, notification and elicitation rows behave as before", () => {
    const s = reduce([
      { kind: "command", uuid: "k1", ts: "t", command: "/clear", args: "", output: null } as unknown as ChatEvent,
      { kind: "notification", uuid: "n1", ts: "t", text: "hi" } as unknown as ChatEvent,
      { kind: "notification", uuid: "n1", ts: "t", text: "dup" } as unknown as ChatEvent,
      { kind: "elicitation", uuid: "e1", ts: "t", elicitationId: "q", message: "?" } as unknown as ChatEvent,
    ]);
    expect(s.events.map((e) => `${e.kind}:${e.uuid}`)).toEqual(["command:k1", "notification:n1", "elicitation:e1"]);
  });
});

describe("renderChatEvent draws through the registry", () => {
  it("a dummy entry for a kind is drawn", () => {
    dummyEvent("dummy-kind");
    render(<>{renderChatEvent(ctx({ kind: "dummy-kind", uuid: "d1", ts: "t" } as unknown as TimelineChatEvent))}</>);
    expect(screen.getByTestId("dummy-event-dummy-kind")).toHaveTextContent("d1");
  });

  it("a kind without an entry draws nothing", () => {
    const { container } = render(
      <>{renderChatEvent(ctx({ kind: "no-such-kind", uuid: "x", ts: "t" } as unknown as TimelineChatEvent))}</>,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("a message keeps its jump target", () => {
    const { container } = render(<>{renderChatEvent(ctx(message(), { flash: true }))}</>);
    const row = container.querySelector('[data-msg-uuid="m1"]');
    expect(row).not.toBeNull();
    expect(row).toHaveAttribute("data-jump-flash", "true");
  });

  it("a broken entry shows one quiet card with Reload; the next row keeps working", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    dummyEvent("dummy-broken", {
      render: () => {
        throw new Error("boom");
      },
    });
    render(
      <div>
        {renderChatEvent(ctx({ kind: "dummy-broken", uuid: "b1", ts: "t" } as unknown as TimelineChatEvent))}
        {renderChatEvent(ctx(message({ uuid: "m2", text: "still here" })))}
      </div>,
    );
    expect(screen.getByTestId("building-block-error")).toBeInTheDocument();
    expect(screen.getByText("still here")).toBeInTheDocument();
    spy.mockRestore();
  });
});

describe("the `card` entry hands the row to chat.card", () => {
  it("a card kind with a chat.card entry is drawn by it, with the card itself", () => {
    dummyCard("dummy-run");
    render(<>{renderChatEvent(ctx(card({ cardKind: "dummy-run" })))}</>);
    const el = screen.getByTestId("dummy-card-dummy-run");
    expect(el).toHaveTextContent("c1");
    expect(el).toHaveAttribute("data-ref", "00000000-0000-0000-0000-000000000001");
  });

  it("a card kind without an entry falls back per CHAT_CARD_FALLBACK (card → text)", () => {
    render(<>{renderChatEvent(ctx(card({ cardKind: "no-such-card" })))}</>);
    expect(screen.getByTestId("teammate-row")).toBeInTheDocument();
    expect(screen.getByTestId("teammate-text")).toHaveTextContent("no-such-card");
  });

  it("a card without a kind falls back to text too", () => {
    render(<>{renderChatEvent(ctx(card({ cardKind: null })))}</>);
    expect(screen.getByTestId("teammate-row")).toBeInTheDocument();
  });

  it("MC's own text card shows its stored text", () => {
    render(<>{renderChatEvent(ctx(card({ cardKind: "text", snapshot: { text: "card could not be resolved" } })))}</>);
    expect(screen.getByTestId("teammate-text")).toHaveTextContent("card could not be resolved");
  });

  it("a broken chat.card entry stays in its row", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    dummyCard("dummy-crash", {
      render: () => {
        throw new Error("boom");
      },
    });
    render(<>{renderChatEvent(ctx(card({ cardKind: "dummy-crash" })))}</>);
    expect(screen.getByTestId("building-block-error")).toBeInTheDocument();
    spy.mockRestore();
  });
});

describe("detail levels read the registry", () => {
  const rows: TimelineChatEvent[] = [
    message({ uuid: "u1", role: "user", text: "q" }),
    { kind: "tool", uuid: "t1", ts: "t", toolUseId: "x", name: "Bash", title: "ls", input: {}, result: "ok", sidechain: false } as unknown as TimelineChatEvent,
    message({ uuid: "a1", text: "first" }),
    card({ uuid: "c1" }),
    message({ uuid: "a2", text: "last" }),
  ];

  it("a card stays visible at every level, like a question card", () => {
    for (const level of ["answer", "compact", "normal", "verbose"] as const) {
      expect(filterByDetailLevel(rows, level).map((e) => e.uuid), level).toContain("c1");
    }
  });

  it("other kinds keep their levels", () => {
    expect(filterByDetailLevel(rows, "answer").map((e) => e.uuid)).toEqual(["u1", "c1", "a2"]);
    expect(filterByDetailLevel(rows, "compact").map((e) => e.uuid)).toEqual(["u1", "a1", "c1", "a2"]);
  });
});

describe("one way in", () => {
  const SRC = join(__dirname, "..", "..");
  const files = (dir: string): string[] =>
    readdirSync(dir).flatMap((n) => {
      const p = join(dir, n);
      if (statSync(p).isDirectory()) return n === "__tests__" || n === "node_modules" ? [] : files(p);
      return /\.tsx?$/.test(n) && !/\.test\.tsx?$/.test(n) ? [p] : [];
    });

  it("only chatEvents.tsx registers chat.event entries", () => {
    const writers = files(SRC)
      .filter((p) => /\bchatEvents\.register\s*\(/.test(readFileSync(p, "utf8")))
      .map((p) => relative(SRC, p));
    expect(writers).toEqual(["extensionPoints/chatEvents.tsx"]);
  });

  it("ChatView keeps no switch over event kinds to draw a row", () => {
    const text = readFileSync(join(SRC, "components/chat/ChatView.tsx"), "utf8");
    expect(text).not.toMatch(/function renderTimelineEvent/);
    expect(text).not.toMatch(/case "notification":/);
    expect(text).not.toMatch(/item\.event\.kind === "elicitation"/);
    expect(text).toMatch(/renderChatEvent\(/);
  });

  it("the reducer lists no plain row kinds of its own", () => {
    const text = readFileSync(join(SRC, "hooks/useChatStream.ts"), "utf8");
    expect(text).not.toMatch(/case "command":/);
    expect(text).not.toMatch(/case "notification":/);
    expect(text).not.toMatch(/case "elicitation":/);
    expect(text).toMatch(/isTimelineKind\(/);
  });
});
