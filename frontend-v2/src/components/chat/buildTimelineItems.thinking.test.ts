/**
 * buildTimelineItems — consecutive thinking events of one turn are ONE
 * thinking row (operator finding 28.11.2026: an omp agent over ACP stored a
 * short thought as ten rows, one per word, while background subagents
 * reported). Rows already stored that way must still read as one thought.
 */
import { describe, it, expect } from "vitest";
import { buildTimelineItems, mergeAdjacentThinking } from "./buildTimelineItems";
import type { MessageEvent, ThinkingEvent, ToolEvent } from "@/lib/chatTypes";

function thinking(ts: string, text: string, durationMs?: number, sidechain = false): ThinkingEvent {
  return { kind: "thinking", uuid: `th-${ts}`, ts, text, sidechain, ...(durationMs !== undefined ? { durationMs } : {}) };
}

function msg(ts: string, role: MessageEvent["role"], text = "x"): MessageEvent {
  return { kind: "message", uuid: `m-${ts}`, ts, role, text, model: null, sidechain: false };
}

function tool(ts: string): ToolEvent {
  return {
    kind: "tool", uuid: `t-${ts}`, ts, name: "Bash", title: "$ ls", detail: {},
    toolUseId: `tu-${ts}`, result: "ok", status: "done", stats: null, sidechain: false,
  };
}

/** The live sequence (chat_events seq 24–34), times and durations as stored. */
const PER_WORD: Array<[string, string, number]> = [
  ["2026-11-28T14:30:00.183Z", "Just", 22],
  ["2026-11-28T14:30:00.640Z", " a", 103],
  ["2026-11-28T14:30:00.944Z", " light", 111],
  ["2026-11-28T14:30:00.976Z", " acknowledgment", 7],
  ["2026-11-28T14:30:01.127Z", ".", 27],
  ["2026-11-28T14:30:01.398Z", " No", 98],
  ["2026-11-28T14:30:01.549Z", " tool", 116],
  ["2026-11-28T14:30:01.701Z", " calls", 99],
  ["2026-11-28T14:30:01.850Z", " needed", 47],
  ["2026-11-28T14:30:02.033Z", ".", 30],
];

function perWordTurn() {
  return [
    msg("2026-11-28T14:29:58.544Z", "user", "not bad"),
    ...PER_WORD.map(([ts, text, d]) => thinking(ts, text, d)),
    msg("2026-11-28T14:30:03.095Z", "assistant", "Danke."),
  ];
}

describe("buildTimelineItems — one thought is one row", () => {
  it("ten stored per-word thinking rows render as ONE thinking row", () => {
    const items = buildTimelineItems(perWordTurn());
    expect(items.map((i) => i.kind)).toEqual(["single", "single", "single"]);
    const th = items[1].kind === "single" ? items[1].event : null;
    expect(th?.kind).toBe("thinking");
    expect(th && th.kind === "thinking" && th.text).toBe("Just a light acknowledgment. No tool calls needed.");
    // Keyed by the first row, stands at the first row's time.
    expect(th?.uuid).toBe("th-2026-11-28T14:30:00.183Z");
    expect(th?.ts).toBe("2026-11-28T14:30:00.183Z");
    // Duration spans from the thought's start to the last word: ~1.87 s.
    expect(th && th.kind === "thinking" && th.durationMs).toBe(1872);
  });

  it("a normal turn with one thinking row is unchanged", () => {
    const events = [msg("2026-11-28T14:27:39Z", "user"), thinking("2026-11-28T14:27:40Z", "User says thanks.", 360),
      msg("2026-11-28T14:27:41Z", "assistant")];
    expect(mergeAdjacentThinking(events)).toBe(events);
    expect(buildTimelineItems(events).map((i) => (i.kind === "single" ? i.event : null))).toEqual(events);
  });

  it("thinking — tool call — thinking stays two thoughts", () => {
    const items = buildTimelineItems([
      thinking("2026-11-28T10:00:00Z", "First."), tool("2026-11-28T10:00:01Z"),
      thinking("2026-11-28T10:00:02Z", "Second."), msg("2026-11-28T10:00:03Z", "assistant"),
    ]);
    const group = items.find((i) => i.kind === "activity");
    expect(group && group.kind === "activity" && group.events.map((e) => e.kind)).toEqual(["thinking", "tool", "thinking"]);
  });

  it("thinking — answer — thinking stays two thoughts", () => {
    const out = mergeAdjacentThinking([
      thinking("2026-11-28T10:00:00Z", "One."), msg("2026-11-28T10:00:01Z", "assistant"),
      thinking("2026-11-28T10:00:02Z", "Two."),
    ]);
    expect(out.filter((e) => e.kind === "thinking")).toHaveLength(2);
  });

  it("a subagent's thought never merges into the main thread's", () => {
    const out = mergeAdjacentThinking([
      thinking("2026-11-28T10:00:00Z", "Main."), thinking("2026-11-28T10:00:01Z", "Helper.", undefined, true),
    ]);
    expect(out).toHaveLength(2);
  });

  it("rows without a recorded duration merge without inventing one", () => {
    const out = mergeAdjacentThinking([
      thinking("2026-11-28T10:00:00Z", "a"), thinking("2026-11-28T10:00:01Z", "b"),
    ]);
    expect(out).toHaveLength(1);
    expect(out[0].kind === "thinking" && out[0].text).toBe("ab");
    expect(out[0].kind === "thinking" && out[0].durationMs).toBeUndefined();
  });

  it("a row whose sidechain flag is missing counts as main thread (no split)", () => {
    // Rows from older stores can lack the flag at runtime; missing = false.
    const loose = { ...thinking("2026-11-28T10:00:01Z", "b") } as Partial<ThinkingEvent>;
    delete loose.sidechain;
    const out = mergeAdjacentThinking([thinking("2026-11-28T10:00:00Z", "a"), loose as ThinkingEvent]);
    expect(out).toHaveLength(1);
    expect(out[0].kind === "thinking" && out[0].text).toBe("ab");
  });

  it("the merged thought is the same object on every render of the same rows", () => {
    // mergeTimeline reuses unchanged items by identity; a fresh object per
    // render would re-render every merged thought on each preview tick.
    const rows = perWordTurn();
    const a = mergeAdjacentThinking(rows);
    const b = mergeAdjacentThinking([...rows]);
    expect(a[1]).toBe(b[1]);
    // A changed row gives a new merged object.
    const changed = rows.map((e, i) => (i === 3 ? { ...e } : e));
    expect(mergeAdjacentThinking(changed)[1]).not.toBe(a[1]);
  });
});
