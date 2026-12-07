import { describe, it, expect } from "vitest";
import { resolveAliveness } from "@/lib/chatTypes";
import {
  isSessionClearingCommand,
  retireEchoesAnsweredByRollover,
  chatReducer,
  markEchoRetried,
  markEchoStarting,
  createInitialChatState,
  markUnconfirmedEchoes,
  reconcilePendingEchoes,
  takeQueuedEchoes,
  withdrawPendingEcho,
  ECHO_CONFIRM_TIMEOUT_MS,
  MAX_CHAT_EVENTS,
  seedSequence,
  sendAwaitsAnswer,
  type PendingEcho,
} from "./useChatStream";
import type {
  ChatEvent,
  CommandEvent,
  MessageEvent,
  PreviewEvent,
  SessionChangedEvent,
  StateEvent,
  ThinkingEvent,
  TodoEvent,
  ToolEvent,
  ToolOutputEvent,
  UsageEvent,
} from "@/lib/chatTypes";

// Tests the exported pure `chatReducer(state, event)` — not the hook itself
// (per task brief: the hook wires TanStack Query + useSSE around it, which
// needs a QueryClientProvider + EventSource mocking to exercise properly and
// is out of scope here).

function msg(uuid: string, text = "hi", role: MessageEvent["role"] = "user"): MessageEvent {
  return { kind: "message", uuid, ts: "2026-08-15T00:00:00Z", role, text, model: null, sidechain: false };
}

function tool(
  uuid: string,
  toolUseId: string | null,
  overrides: Partial<ToolEvent> = {},
): ToolEvent {
  return {
    kind: "tool",
    uuid,
    ts: "2026-08-15T00:00:00Z",
    name: "Read",
    title: "Read foo.py",
    detail: { file_path: "/foo.py" },
    toolUseId,
    result: null,
    status: "done",
    stats: null,
    sidechain: false,
    ...overrides,
  };
}

describe("chatReducer", () => {
  it("appends a message event", () => {
    const state = chatReducer(createInitialChatState(), msg("u1"));
    expect(state.events).toHaveLength(1);
    expect(state.events[0]).toMatchObject({ kind: "message", uuid: "u1" });
  });

  it("ignores a duplicate uuid for non-tool events", () => {
    let state = chatReducer(createInitialChatState(), msg("u1", "first"));
    state = chatReducer(state, msg("u1", "second"));
    expect(state.events).toHaveLength(1);
    expect((state.events[0] as MessageEvent).text).toBe("first");
  });

  it("replaces a tool event with the same toolUseId (result merge)", () => {
    let state = chatReducer(createInitialChatState(), tool("u1", "tu-1"));
    expect(state.events).toHaveLength(1);
    expect((state.events[0] as ToolEvent).result).toBeNull();

    state = chatReducer(
      state,
      tool("u1", "tu-1", { result: "file contents", status: "done" }),
    );
    expect(state.events).toHaveLength(1);
    expect((state.events[0] as ToolEvent).result).toBe("file contents");
  });

  it("replaces and marks error status on a failed tool result", () => {
    let state = chatReducer(createInitialChatState(), tool("u1", "tu-1"));
    state = chatReducer(state, tool("u1", "tu-1", { result: "boom", status: "error" }));
    expect(state.events).toHaveLength(1);
    expect((state.events[0] as ToolEvent).status).toBe("error");
  });

  it("keeps two parallel tool calls from the same assistant turn distinct (same uuid, different toolUseId)", () => {
    // Claude Code stamps every block in one assistant entry with the same
    // top-level uuid — an entry with two tool_use blocks produces two
    // ToolEvents sharing that uuid but distinct toolUseIds. A naive
    // dedup-by-uuid-alone reducer would collapse the second call into the
    // first; this is the regression guard for that.
    let state = chatReducer(createInitialChatState(), tool("turn-1", "tu-a", { title: "Read a.py" }));
    state = chatReducer(state, tool("turn-1", "tu-b", { title: "Read b.py" }));
    expect(state.events).toHaveLength(2);
    expect((state.events[0] as ToolEvent).title).toBe("Read a.py");
    expect((state.events[1] as ToolEvent).title).toBe("Read b.py");
  });

  it("updates the state slot without touching the events list", () => {
    const stateEv: StateEvent = { kind: "state", status: "working", prompt: null };
    const state = chatReducer(createInitialChatState(), stateEv);
    expect(state.events).toHaveLength(0);
    expect(state.state).toEqual(stateEv);
  });

  it("updates the usage slot without touching the events list", () => {
    const usageEv: UsageEvent = {
      kind: "usage",
      uuid: "u1",
      ts: "2026-08-15T00:00:00Z",
      inputTokens: 100,
      outputTokens: 20,
      model: "claude-sonnet-5",
      effort: null,
    };
    const state = chatReducer(createInitialChatState(), usageEv);
    expect(state.events).toHaveLength(0);
    expect(state.usage).toEqual(usageEv);
  });

  it("clears events and bumps sessionChangedAt on session_changed", () => {
    let state = chatReducer(createInitialChatState(), msg("u1"));
    state = chatReducer(state, msg("u2"));
    expect(state.events).toHaveLength(2);

    const sessionChanged: SessionChangedEvent = { kind: "session_changed" };
    state = chatReducer(state, sessionChanged);
    expect(state.events).toHaveLength(0);
    expect(state.sessionChangedAt).toBe(1);

    // A second rollover keeps incrementing so the hook can detect it even
    // if events were re-seeded to the same length in between.
    state = chatReducer(state, sessionChanged);
    expect(state.sessionChangedAt).toBe(2);
  });

  it("keeps the state across a session switch, but clears the usage", () => {
    // Two compartments, two answers — the name of the test used to promise
    // both and only checked one.
    //
    // STATE stays: it describes the agent and its terminal. A
    // rollover switches the transcript file, not the agent; clearing
    // it only produced a flicker after "Status unklar".
    //
    // USAGE goes: the tokens belonged to the deleted conversation. If they
    // stayed, the context ring would keep showing e.g. 87 % after /clear until
    // the agent answers next — for an idle agent
    // arbitrarily long.
    let state = chatReducer(createInitialChatState(), {
      kind: "state",
      status: "idle",
      prompt: null,
    } as StateEvent);
    state = chatReducer(state, {
      kind: "usage", uuid: "x1", ts: "2026-08-21T00:00:00Z",
      inputTokens: 1000, outputTokens: 200, model: "opus", contextPct: 87,
    } as unknown as UsageEvent);
    state = chatReducer(state, msg("u1"));
    state = chatReducer(state, { kind: "session_changed" } as SessionChangedEvent);

    expect(state.state).toEqual({ kind: "state", status: "idle", prompt: null });
    expect(state.usage).toBeNull();
    expect(state.events).toEqual([]);
  });

  it("handles thinking and command events like other timeline kinds", () => {
    const thinking: ThinkingEvent = {
      kind: "thinking",
      uuid: "t1",
      ts: "2026-08-15T00:00:00Z",
      text: "pondering",
      sidechain: false,
    };
    const command: CommandEvent = {
      kind: "command",
      uuid: "c1",
      ts: "2026-08-15T00:00:00Z",
      command: "/compact",
    };
    let state = chatReducer(createInitialChatState(), thinking);
    state = chatReducer(state, command);
    expect(state.events).toHaveLength(2);
    expect(state.events.map((e) => e.kind)).toEqual(["thinking", "command"]);
  });

  it("caps events at MAX_CHAT_EVENTS, dropping the oldest", () => {
    let state = createInitialChatState();
    const total = MAX_CHAT_EVENTS + 10;
    for (let i = 0; i < total; i++) {
      state = chatReducer(state, msg(`u${i}`));
    }
    expect(state.events).toHaveLength(MAX_CHAT_EVENTS);
    // The oldest 10 were dropped — first surviving event is u10, last is u(total-1).
    expect((state.events[0] as MessageEvent).uuid).toBe("u10");
    expect((state.events[state.events.length - 1] as MessageEvent).uuid).toBe(`u${total - 1}`);
  });

  it("keeps dedup/replace working correctly after an eviction reindex", () => {
    let state = createInitialChatState();
    const total = MAX_CHAT_EVENTS + 5;
    for (let i = 0; i < total; i++) {
      state = chatReducer(state, tool(`u${i}`, `tu-${i}`));
    }
    // Replace a still-present tool event (u(total-1), the most recent) after
    // eviction has rebuilt the index — must still resolve by toolUseId.
    state = chatReducer(
      state,
      tool(`u${total - 1}`, `tu-${total - 1}`, { result: "done!", status: "done" }),
    );
    expect(state.events).toHaveLength(MAX_CHAT_EVENTS);
    const last = state.events[state.events.length - 1] as ToolEvent;
    expect(last.result).toBe("done!");
  });

  it("ignores unknown event kinds without throwing", () => {
    const weird = { kind: "_tool_result" } as unknown as ChatEvent;
    const before = createInitialChatState();
    const after = chatReducer(before, weird);
    expect(after).toBe(before);
  });
});


// ── Optimistic echo rules ────────────────────────────────────────────────────
// The three decisions that decide whether the operator ever sees a duplicated
// or a lying bubble. Pure, so they are tested without React.

function echo(overrides: Partial<PendingEcho> = {}): PendingEcho {
  return { id: "e1", text: "hallo", sentAt: 1_000, status: "pending", ...overrides };
}


describe("Live-Vorschau (preview) — eigenes Fach, nie Zeitachse", () => {
  const preview = (text: string): PreviewEvent =>
    ({ kind: "preview", uuid: null, ts: "2026-08-31T00:00:00Z", text, source: "pane" });


  it("puts the preview into its own compartment and leaves the timeline alone", () => {
    const state = chatReducer(createInitialChatState(), preview("I am looking at the file"));
    expect(state.events).toHaveLength(0);
    expect(state.preview?.text).toBe("I am looking at the file");
  });

  it("replaces an older preview with the newer one", () => {
    let state = chatReducer(createInitialChatState(), preview("erst"));
    state = chatReducer(state, preview("dann"));
    expect(state.preview?.text).toBe("dann");
  });

  it("is replaced by the real answer", () => {
    let state = chatReducer(createInitialChatState(), preview("laeuft…"));
    state = chatReducer(state, msg("a1", "Fertig.", "assistant"));
    expect(state.preview).toBeNull();
    expect(state.events).toHaveLength(1);
  });

  it("stays put when only the operator writes something", () => {
    let state = chatReducer(createInitialChatState(), preview("laeuft…"));
    state = chatReducer(state, msg("u1", "and then?", "user"));
    expect(state.preview?.text).toBe("laeuft…");
  });

  it("expires as soon as the agent is idle — an orphan without an answer is no answer", () => {
    let state = chatReducer(createInitialChatState(), preview("laeuft…"));
    state = chatReducer(state, { kind: "state", status: "working", prompt: null });
    expect(state.preview?.text).toBe("laeuft…");
    state = chatReducer(state, { kind: "state", status: "idle", prompt: null });
    expect(state.preview).toBeNull();
  });

  it("verfaellt beim Sitzungswechsel", () => {
    let state = chatReducer(createInitialChatState(), preview("laeuft…"));
    state = chatReducer(state, { kind: "session_changed" });
    expect(state.preview).toBeNull();
  });

  // Review Z3: a chat turn that ends while a TASK turn runs (the operator
  // stops it mid answer) reports task_working / waiting_model, not idle —
  // the chat is at rest all the same, its half answer must not stay.
  it.each(["task_working", "waiting_model"] as const)(
    "also expires when the chat is idle and only a task is running (%s)",
    (status) => {
      let state = chatReducer(createInitialChatState(), preview("Halbe Antw"));
      state = chatReducer(state, { kind: "state", status: "working", prompt: null });
      state = chatReducer(state, { kind: "state", status, prompt: null });
      expect(state.preview).toBeNull();
    },
  );
});

describe("laufender Gedanke (preview.block = thinking, 20.10.2026)", () => {
  const thought = (text: string): PreviewEvent => ({
    kind: "preview", uuid: null, ts: "2026-10-20T09:00:00Z", text, source: "acp",
    block: "thinking", chars: text.length, startedAt: "2026-10-20T08:59:00Z",
  });
  const answer = (text: string): PreviewEvent =>
    ({ kind: "preview", uuid: null, ts: "2026-10-20T09:00:01Z", text, source: "acp" });
  const tool: ToolEvent = {
    kind: "tool", uuid: "t1", ts: "2026-10-20T09:00:02Z", name: "bash", title: "$ ls",
    detail: null, result: null, status: "pending", toolUseId: "call-1",
  } as unknown as ToolEvent;
  const done: ThinkingEvent = {
    kind: "thinking", uuid: "th1", ts: "2026-10-20T09:00:02Z", text: "fertig gedacht",
    sidechain: false, durationMs: 60_000,
  };

  it("sits in the preview compartment with size and start", () => {
    const state = chatReducer(createInitialChatState(), thought("ich denke"));
    expect(state.preview?.block).toBe("thinking");
    expect(state.preview?.startedAt).toBe("2026-10-20T08:59:00Z");
    expect(state.events).toHaveLength(0);
  });

  it("ends with the next tool call", () => {
    let state = chatReducer(createInitialChatState(), thought("ich denke"));
    state = chatReducer(state, tool);
    expect(state.preview).toBeNull();
    expect(state.events).toHaveLength(1);
  });

  it("ends when the finished thought is in the history — never twice", () => {
    let state = chatReducer(createInitialChatState(), thought("ich denke"));
    state = chatReducer(state, done);
    expect(state.preview).toBeNull();
    expect(state.events.map((e) => e.kind)).toEqual(["thinking"]);
  });

  it("is replaced by the beginning answer", () => {
    let state = chatReducer(createInitialChatState(), thought("ich denke"));
    state = chatReducer(state, answer("Die Antwort"));
    expect(state.preview?.block).toBeUndefined();
    expect(state.preview?.text).toBe("Die Antwort");
  });

  it("an answer preview still survives a tool call as before", () => {
    let state = chatReducer(createInitialChatState(), answer("I will take a look"));
    state = chatReducer(state, tool);
    expect(state.preview?.text).toBe("I will take a look");
  });
});

/* Spec A PR-0 (M6): the preview file and the transcript are two files without
   a shared order. The tailer reads the preview file BEFORE the transcript in
   each tick, so a snapshot of text that has just become a permanent line can
   arrive AFTER that line — and stood under it as a second copy until the next
   snapshot (after a tool call: minutes). Once the bridge writes one line per
   text segment (PR-1) this race happens once per segment. Same rule as
   `seedSequence` and the server's task block: a snapshot not newer than the
   newest assistant line / finished thought is overtaken. */
describe("stale preview after a settled line (Spec A PR-0, M6)", () => {
  const pv = (text: string, ts: string | null, block?: "thinking"): PreviewEvent =>
    ({ kind: "preview", uuid: null, ts, text, source: "acp", ...(block ? { block } : {}) } as PreviewEvent);
  const said = (uuid: string, text: string, ts: string): MessageEvent =>
    ({ ...msg(uuid, text, "assistant"), ts });
  const thought = (uuid: string, ts: string): ThinkingEvent =>
    ({ kind: "thinking", uuid, ts, text: "fertig gedacht", sidechain: false });

  it("discards a snapshot that is older than the newest answer line (no double text)", () => {
    let st = createInitialChatState();
    st = chatReducer(st, said("a1", "I am looking at the file.", "2026-10-22T10:00:05.000Z"));
    st = chatReducer(st, pv("I am looking at the file.", "2026-10-22T10:00:04.900Z"));
    expect(st.preview).toBeNull();
    expect(st.events).toHaveLength(1);
  });

  it("also discards a snapshot with exactly the timestamp of the line", () => {
    let st = createInitialChatState();
    st = chatReducer(st, said("a1", "Text", "2026-10-22T10:00:05.000Z"));
    st = chatReducer(st, pv("Text", "2026-10-22T10:00:05.000Z"));
    expect(st.preview).toBeNull();
  });

  it("discards a snapshot that is older than the newest finished thought", () => {
    let st = createInitialChatState();
    st = chatReducer(st, said("a1", "First this.", "2026-10-22T10:00:01.000Z"));
    st = chatReducer(st, thought("th1", "2026-10-22T10:00:08.000Z"));
    st = chatReducer(st, pv("still thinking", "2026-10-22T10:00:07.000Z", "thinking"));
    expect(st.preview).toBeNull();
  });

  it("keeps a snapshot that is newer than answer and thought (agent keeps writing)", () => {
    let st = createInitialChatState();
    st = chatReducer(st, said("a1", "First this.", "2026-10-22T10:00:01.000Z"));
    st = chatReducer(st, thought("th1", "2026-10-22T10:00:02.000Z"));
    st = chatReducer(st, pv("Now the next section", "2026-10-22T10:00:03.000Z"));
    expect(st.preview?.text).toBe("Now the next section");
  });

  it("compares points in time, not strings (formats of writer and tailer differ)", () => {
    // As strings "…05.500Z" < "…05Z" ('.' sorts before 'Z') — the snapshot
    // would count as older although it is half a second NEWER.
    let st = createInitialChatState();
    st = chatReducer(st, said("a1", "First this.", "2026-10-22T10:00:05Z"));
    st = chatReducer(st, pv("weiter", "2026-10-22T10:00:05.500Z"));
    expect(st.preview?.text).toBe("weiter");
    // ...and an offset form of an OLDER instant still counts as older.
    st = chatReducer(st, said("a2", "Then this.", "2026-10-22T10:00:09.000Z"));
    st = chatReducer(st, pv("Then this.", "2026-10-22T10:00:08.123456+00:00"));
    expect(st.preview).toBeNull();
  });

  it("a stale snapshot does not replace a running newer preview", () => {
    let st = createInitialChatState();
    st = chatReducer(st, said("a1", "Abschnitt eins.", "2026-10-22T10:00:05.000Z"));
    st = chatReducer(st, pv("Section two running", "2026-10-22T10:00:06.000Z"));
    st = chatReducer(st, pv("Abschnitt eins.", "2026-10-22T10:00:04.000Z"));
    expect(st.preview?.text).toBe("Section two running");
  });

  it.each([null, "", "kein Datum"])(
    "keeps a snapshot without a readable timestamp (%s) — never a missing running answer",
    (ts) => {
      let st = createInitialChatState();
      st = chatReducer(st, said("a1", "First this.", "2026-10-22T10:00:05.000Z"));
      st = chatReducer(st, pv("laeuft", ts));
      expect(st.preview?.text).toBe("laeuft");
    },
  );

  // Review PR #933: the bridge stamps a finished thought and the first answer
  // snapshot after it in the same call (`_map_one`) — the same millisecond.
  // Across kinds only an OLDER stamp is stale; the same stamp is new text.
  it("keeps an answer preview with exactly the timestamp of the finished thought", () => {
    let st = createInitialChatState();
    st = chatReducer(st, thought("th1", "2026-10-22T10:00:05.123Z"));
    st = chatReducer(st, pv("Die Antwort beginnt", "2026-10-22T10:00:05.123Z"));
    expect(st.preview?.text).toBe("Die Antwort beginnt");
  });

  it("keeps a running thought with exactly the timestamp of the answer line", () => {
    let st = createInitialChatState();
    st = chatReducer(st, said("a1", "Abschnitt eins.", "2026-10-22T10:00:05.123Z"));
    st = chatReducer(st, pv("still thinking on", "2026-10-22T10:00:05.123Z", "thinking"));
    expect(st.preview?.text).toBe("still thinking on");
  });

  it("across kinds, discards only an OLDER snapshot", () => {
    let st = createInitialChatState();
    st = chatReducer(st, thought("th1", "2026-10-22T10:00:05.123Z"));
    st = chatReducer(st, pv("alte Antwort", "2026-10-22T10:00:05.122Z"));
    expect(st.preview).toBeNull();
  });

  // Review PR #933: a pane preview (Claude Code) carries the BACKEND clock,
  // transcript lines the agent's. The tailer already cuts the pane text off
  // behind the last permanent line (pane anchor), in the same loop that reads
  // the transcript — the reducer must not compare the two clocks.
  it("does not check a screen preview (different clock; the tailer cuts it off itself)", () => {
    let st = createInitialChatState();
    st = chatReducer(st, said("a1", "First this.", "2026-10-22T10:00:05.000Z"));
    st = chatReducer(st, { ...pv("Now the next one", "2026-10-22T10:00:04.400+00:00"), source: "pane" });
    expect(st.preview?.text).toBe("Now the next one");
  });

  it("a line from the operator and a tool end nothing", () => {
    let st = createInitialChatState();
    st = chatReducer(st, said("a1", "First this.", "2026-10-22T10:00:01.000Z"));
    st = chatReducer(st, { ...msg("u1", "and then?", "user"), ts: "2026-10-22T10:00:09.000Z" });
    st = chatReducer(st, {
      kind: "tool", uuid: "t1", ts: "2026-10-22T10:00:09.500Z", name: "bash", title: "$ ls",
      detail: null, result: null, status: "pending", toolUseId: "call-9",
    } as unknown as ToolEvent);
    st = chatReducer(st, pv("Antwort laeuft", "2026-10-22T10:00:02.000Z"));
    expect(st.preview?.text).toBe("Antwort laeuft");
  });
});

describe("mixed blocks under one uuid (omp)", () => {
  it("keeps thinking AND answer when both carry the same entry uuid", () => {
    // Measured LIVE on a real omp transcript of an agent (2026-08-21): 10 of 25
    // entries carry `thinking` AND `message` under the same uuid — the
    // omp adapter writes both blocks into ONE line. With the uuid alone
    // as the key, the answer counted as a duplicate of the thinking and was
    // dropped: the agent visibly thought in the chat and never said anything.
    //
    // With Claude Code this goes unnoticed (one line per block), but the
    // backend parser explicitly supports mixed blocks —
    // so the trap was waiting for the first adapter that uses it.
    const think: ThinkingEvent = {
      kind: "thinking", uuid: "a1", ts: "2026-08-21T00:00:00Z", text: "ueberlege", sidechain: false,
    };
    const answer = msg("a1", "here is the answer", "assistant");

    let st = createInitialChatState();
    st = chatReducer(st, think);
    st = chatReducer(st, answer);

    expect(st.events.map((e) => e.kind)).toEqual(["thinking", "message"]);
    expect(st.events[1]).toMatchObject({ text: "here is the answer" });
  });

  it("still discards a REAL duplicate — same kind, same uuid", () => {
    // Control: the protection against doubly delivered lines (Claude Code
    // repeats a line when resuming a session) must not
    // get lost.
    let st = createInitialChatState();
    st = chatReducer(st, msg("b1", "einmal"));
    st = chatReducer(st, msg("b1", "nochmal"));

    expect(st.events).toHaveLength(1);
    expect(st.events[0]).toMatchObject({ text: "einmal" });
  });
});

describe("seedSequence — Historie vor bereits eingetroffenen Live-Zeilen", () => {
  it("restores the order when a live line arrived before the history", () => {
    // Both sources start at the same time. With a WORKING agent,
    // a live line can arrive before the history answer — it then stood
    // alone in the list, and the history was appended BEHIND it. What
    // showed was the newest message at the very top, the conversation below, and
    // the jump to the end landed on the oldest instead of the newest line.
    const history = [msg("h1", "erste"), msg("h2", "zweite")];
    const live = [msg("l1", "gerade eben")];

    let st = createInitialChatState();
    for (const ev of seedSequence(history, live)) st = chatReducer(st, ev);

    expect(st.events.map((e) => (e as MessageEvent).text)).toEqual([
      "erste", "zweite", "gerade eben",
    ]);
  });

  it("lets a line that is in BOTH sources through only once", () => {
    // The tailer attaches at the end of the file on connect, the history reads
    // up to the read time — so a line can occur in both.
    const shared = msg("s1", "doppelt geliefert");

    let st = createInitialChatState();
    for (const ev of seedSequence([shared], [shared])) st = chatReducer(st, ev);

    expect(st.events).toHaveLength(1);
  });
});

describe("seedSequence — veraltete Preview-Zeilen sterben beim Seed", () => {
  const pv = (text: string, ts: string): PreviewEvent =>
    ({ kind: "preview", uuid: null, ts, text, source: "acp" });
  const pv2 = (text: string, ts: string): PreviewEvent =>
    ({ kind: "preview", uuid: null, ts, text, source: "acp" });

  it("wirft gepufferte Preview-Zeilen der BEREITS fertigen Antwort weg (doppelte Antwort)", () => {
    // Operator, 2026-09-14: after the end of the turn the answer showed twice — once
    // as message (history), once as LIVE PREVIEW (buffered preview
    // lines of the same answer; the previews/ file survives the turn).
    const answer = msg("a1", "Fertige Antwort.", "assistant");
    answer.ts = "2026-08-15T00:00:05Z";
    const stalePreview = pv("Fertige Antwort.", "2026-08-15T00:00:03Z");

    let st = createInitialChatState();
    for (const ev of seedSequence([answer], [stalePreview])) st = chatReducer(st, ev);

    // The preview must not presuppose the confirmed answer:
    expect(st.preview).toBeNull();
    expect(st.events).toHaveLength(1);
  });

  it("keeps a preview that comes AFTER the last answer (agent keeps writing)", () => {
    const answer = msg("a1", "Fertig.", "assistant");
    answer.ts = "2026-08-15T00:00:05Z";
    const live = pv("naechster Zug laeuft…", "2026-08-15T00:00:09Z");

    let st = createInitialChatState();
    for (const ev of seedSequence([answer], [live])) st = chatReducer(st, ev);

    expect(st.preview?.text).toBe("naechster Zug laeuft…");
  });

  it("compares points in time, not strings (…05.500Z is AFTER …05Z)", () => {
    const answer = msg("a1", "Fertig.", "assistant");
    answer.ts = "2026-08-15T00:00:05Z";
    const live = pv("naechster Zug laeuft…", "2026-08-15T00:00:05.500Z");
    expect(seedSequence([answer], [live])).toContain(live);
    const older = pv("Fertig.", "2026-08-15T00:00:04.999+00:00");
    expect(seedSequence([answer], [older])).not.toContain(older);
  });

  it("keeps previews when the history has no assistant message yet", () => {
    const live = pv("erste Zeile…", "2026-08-15T00:00:01Z");
    let st = createInitialChatState();
    for (const ev of seedSequence([], [live])) st = chatReducer(st, ev);
    expect(st.preview?.text).toBe("erste Zeile…");
  });
});

describe("preview waits for the seed (calm initial build, no flicker)", () => {
  /* This is the behaviour of useChatStream itself: before seeding, preview
     frames go into the buffer instead of straight into the reducer. Tested
     at the seedSequence level + the buffer rule is hook-internal — here as
     a contract test of the rule the hook implements: a preview before the
     seed lands in the buffer and is only replayed AFTER the seed if it
     has not overtaken the last answer. */
  it("Rule: preview + then message in the buffer -> preview dies at the seed", () => {
    const p: PreviewEvent =
      { kind: "preview", uuid: null, ts: "2026-08-15T00:00:04Z", text: "Die Antwort.", source: "acp" };
    const answer = msg("a1", "Die Antwort.", "assistant");
    answer.ts = "2026-08-15T00:00:05Z";
    let st = createInitialChatState();
    for (const ev of seedSequence([answer], [p])) st = chatReducer(st, ev);
    expect(st.preview).toBeNull();
  });
});

describe("reconcilePendingEchoes", () => {
  it("retires the echo whose text the transcript just confirmed", () => {
    const a = echo({ id: "a", text: "erste" });
    const b = echo({ id: "b", text: "zweite" });

    expect(reconcilePendingEchoes([a, b], "zweite")).toEqual([a]);
  });

  it("ignores whitespace differences — the CLI may re-wrap what it received", () => {
    const a = echo({ id: "a", text: "do  this\n please" });

    expect(reconcilePendingEchoes([a], "do this please")).toEqual([]);
  });

  it("retires the oldest echo when nothing matches, rather than risk a double bubble", () => {
    const a = echo({ id: "a", text: "erste" });
    const b = echo({ id: "b", text: "zweite" });

    // A visible duplicate is worse than dropping a local copy of a message that
    // is on screen either way.
    expect(reconcilePendingEchoes([a, b], "etwas ganz anderes")).toEqual([b]);
  });

  it("never doubles: two confirmations retire two echoes", () => {
    const a = echo({ id: "a", text: "erste" });
    const b = echo({ id: "b", text: "zweite" });

    const afterFirst = reconcilePendingEchoes([a, b], "erste");
    expect(reconcilePendingEchoes(afterFirst, "zweite")).toEqual([]);
  });

  it("does nothing when there is no echo to retire", () => {
    expect(reconcilePendingEchoes([], "irgendwas")).toEqual([]);
  });
});

describe("withdrawPendingEcho", () => {
  it("removes the newest echo with that text (the send that just failed)", () => {
    const older = echo({ id: "old", text: "gleich", sentAt: 1_000 });
    const newer = echo({ id: "new", text: "gleich", sentAt: 2_000 });

    expect(withdrawPendingEcho([older, newer], "gleich")).toEqual([older]);
  });

  it("leaves the list alone when the text isn't pending", () => {
    const a = echo({ id: "a", text: "hallo" });
    expect(withdrawPendingEcho([a], "was anderes")).toEqual([a]);
  });
});

describe("markUnconfirmedEchoes", () => {
  it("flips an echo that has gone unacknowledged past the timeout", () => {
    const a = echo({ sentAt: 1_000 });
    const [flipped] = markUnconfirmedEchoes([a], 1_000 + ECHO_CONFIRM_TIMEOUT_MS);

    expect(flipped.status).toBe("unconfirmed");
  });

  // The operator's live bug: a message sent while the agent works is QUEUED by
  // the CLI and only written once the running turn ends. A turn easily outlasts
  // ten seconds, so the timer accused a message that was perfectly safe.

  it("never warns while the agent is mid-turn, no matter how long it takes", () => {
    const a = echo({ sentAt: 1_000, midTurn: true });
    const [result] = markUnconfirmedEchoes([a], 1_000 + ECHO_CONFIRM_TIMEOUT_MS * 10, true);

    expect(result.status).toBe("queued");
  });

  it("shows a mid-turn send as queued straight away", () => {
    const a = echo({ sentAt: 1_000, midTurn: true });
    expect(markUnconfirmedEchoes([a], 1_100, true)[0].status).toBe("queued");
  });

  it("does not call the message that STARTED the turn queued", () => {
    // Operator finding 04.09.2026 on an omp agent: the first message of a
    // turn wore the clock icon until the turn ended, because omp only writes
    // the transcript at the end. That message was never held — it is the
    // reason the agent is working. It waits silently, without a clock.
    const a = echo({ sentAt: 1_000, midTurn: false });
    const result = markUnconfirmedEchoes([a], 1_000 + ECHO_CONFIRM_TIMEOUT_MS * 10, true);

    expect(result[0].status).toBe("pending");
  });

  it("returns a queued echo to waiting once the turn is over", () => {
    // The queue should now drain, so it counts again rather than staying
    // "queued" forever.
    const a = echo({ sentAt: 1_000, status: "queued" });
    expect(markUnconfirmedEchoes([a], 1_100, false)[0].status).toBe("pending");
  });

  it("restarts the clock when the queue drains, instead of accusing at once", () => {
    // Operator finding 2026-09-03: the message sat safely in the queue for
    // minutes; as soon as the turn was over, it IMMEDIATELY showed as
    // "Nicht bestaetigt" — the counter kept running from the original
    // send time. But after the turn the CLI needs a few
    // seconds to write the line; the ten seconds belong
    // counted from the end of the turn.
    const a = echo({ sentAt: 1_000, status: "queued" });
    const drainedAt = 1_000 + ECHO_CONFIRM_TIMEOUT_MS * 6;
    const [back] = markUnconfirmedEchoes([a], drainedAt, false);
    expect(back.status).toBe("pending");
    expect(back.sentAt).toBe(drainedAt);
    expect(markUnconfirmedEchoes([back], drainedAt + 1_000, false)[0].status).toBe("pending");
  });

  it("still warns on an idle agent after the timeout", () => {
    const a = echo({ sentAt: 1_000 });
    expect(
      markUnconfirmedEchoes([a], 1_000 + ECHO_CONFIRM_TIMEOUT_MS, false)[0].status
    ).toBe("unconfirmed");
  });

  it("never warns about an echo waiting on a starting agent", () => {
    // That one has its own retry in flight.
    const a = echo({ sentAt: 1_000, status: "starting" });
    expect(
      markUnconfirmedEchoes([a], 1_000 + ECHO_CONFIRM_TIMEOUT_MS * 5, false)[0].status
    ).toBe("starting");
  });

  it("leaves a fresh echo pending", () => {
    const a = echo({ sentAt: 1_000 });
    expect(markUnconfirmedEchoes([a], 1_500)[0].status).toBe("pending");
  });

  it("returns the identical array when nothing changed, so no re-render is forced", () => {
    const list = [echo({ sentAt: 1_000 })];
    expect(markUnconfirmedEchoes(list, 1_500)).toBe(list);
  });

  it("does not re-flip an already-unconfirmed echo", () => {
    const list = [echo({ sentAt: 1_000, status: "unconfirmed" })];
    expect(markUnconfirmedEchoes(list, 99_000)).toBe(list);
  });
});


describe("takeQueuedEchoes", () => {
  // Withdrawing: with "Up" the CLI pulls ALL queued messages
  // at once into the input line (queue-operation popAll, live 2026-09-03) —
  // so all queued echoes disappear locally too, and their text comes back in
  // the order of queueing, so the author
  // can edit it.
  it("removes every queued echo and hands their texts back in order", () => {
    const list = [
      echo({ id: "e1", text: "erste", status: "queued" }),
      echo({ id: "e2", text: "bleibt", status: "unconfirmed" }),
      echo({ id: "e3", text: "zweite", status: "queued" }),
    ];
    const { remaining, taken } = takeQueuedEchoes(list);
    expect(taken).toEqual(["erste", "zweite"]);
    expect(remaining.map((e) => e.id)).toEqual(["e2"]);
  });

  it("returns the identical array when nothing is queued", () => {
    const list = [echo({ status: "pending" })];
    expect(takeQueuedEchoes(list).remaining).toBe(list);
  });
});

// ── Aliveness ────────────────────────────────────────────────────────────────
// The rule that stopped the UI from announcing a finished session at one that
// was merely quiet.

describe("resolveAliveness", () => {
  const session = (over: Partial<Parameters<typeof resolveAliveness>[0] & object> = {}) => ({
    sessionId: "s1",
    live: true,
    startedAt: null,
    ...over,
  });

  it("trusts the server's answer when it has one", () => {
    expect(resolveAliveness(session({ aliveness: "ended", live: true }))).toBe("ended");
    expect(resolveAliveness(session({ aliveness: "idle", live: true }))).toBe("idle");
    expect(resolveAliveness(session({ aliveness: "active", live: false }))).toBe("active");
  });

  it("reads a live session as active when the server field is missing", () => {
    expect(resolveAliveness(session({ live: true }))).toBe("active");
  });

  it("reads a NON-live session as idle, never as ended", () => {
    // This is the whole point: `live` is mtime-based, and a stale mtime is not
    // evidence that a session finished. Only the server may claim `ended`.
    expect(resolveAliveness(session({ live: false }))).toBe("idle");
  });

  it("treats a missing session as idle rather than ended", () => {
    expect(resolveAliveness(null)).toBe("idle");
    expect(resolveAliveness(undefined)).toBe("idle");
  });
});


describe("reconcilePendingEchoes — history vs live", () => {
  it("retires an echo the refetched history confirms by text", () => {
    // After a session rollover the confirmation can arrive ONLY through the
    // refetched history; without this the echo would dangle into a false warning.
    const a = echo({ id: "a", text: "mach weiter" });
    expect(
      reconcilePendingEchoes([a], "mach weiter", { allowOldestFallback: false })
    ).toEqual([]);
  });

  it("does NOT retire an echo against an unrelated history message", () => {
    // A rollover page is full of other user messages; the oldest-echo fallback
    // would claim a delivery that never happened.
    const a = echo({ id: "a", text: "mach weiter" });
    expect(
      reconcilePendingEchoes([a], "etwas voellig anderes", { allowOldestFallback: false })
    ).toEqual([a]);
  });

  it("keeps the fallback for a live event, where it is the safer choice", () => {
    const a = echo({ id: "a", text: "mach weiter" });
    expect(reconcilePendingEchoes([a], "umformatiert")).toEqual([]);
  });
});

describe("markEchoStarting / markEchoRetried", () => {
  it("marks the newest matching echo as waiting on a starting agent", () => {
    const older = echo({ id: "old", text: "gleich", sentAt: 1_000 });
    const newer = echo({ id: "new", text: "gleich", sentAt: 2_000 });

    const [a, b] = markEchoStarting([older, newer], "gleich");
    expect(a.status).toBe("pending");
    expect(b.status).toBe("starting");
  });

  it("records the spent retry and returns the echo to ordinary waiting", () => {
    const a = echo({ text: "gleich", status: "starting" });
    const [result] = markEchoRetried([a], "gleich");

    expect(result.status).toBe("pending");
    expect(result.retried).toBe(true);
  });

  it("leaves the list alone when no echo matches", () => {
    const a = echo({ text: "hallo" });
    expect(markEchoStarting([a], "anderes")).toEqual([a]);
    expect(markEchoRetried([a], "anderes")).toEqual([a]);
  });
});

describe("chatReducer — session rollover", () => {
  it("clears the transcript but cannot touch pending echoes", () => {
    // Echoes live OUTSIDE the reducer on purpose (it is a pure projection of the
    // transcript). That design choice is also what makes them survive a
    // rollover — a send that triggers one must not lose its bubble.
    const seeded = chatReducer(createInitialChatState(), {
      kind: "message",
      uuid: "m1",
      ts: "2026-08-17T10:00:00Z",
      role: "assistant",
      text: "hi",
      model: null,
      sidechain: false,
    });
    const rolled = chatReducer(seeded, { kind: "session_changed" });

    expect(rolled.events).toEqual([]);
    expect(Object.keys(rolled)).not.toContain("pendingEchoes");
  });
});


describe("chatReducer — state freshness", () => {
  // "Status settle": the frontend must never keep an older probe result over a
  // newer one. It doesn't cache at all — every state frame replaces the last —
  // so the only residual staleness is the probe's own ~2s poll interval, which
  // is the backend's to shorten, not something the UI can honestly paper over.
  it("always takes the newest state frame", () => {
    let st = chatReducer(createInitialChatState(), {
      kind: "state",
      status: "working",
      prompt: null,
    });
    expect(st.state?.status).toBe("working");

    st = chatReducer(st, { kind: "state", status: "idle", prompt: null });
    expect(st.state?.status).toBe("idle");

    // And back again — no stickiness in either direction.
    st = chatReducer(st, { kind: "state", status: "working", prompt: null });
    expect(st.state?.status).toBe("working");
  });

  it("does not let an assistant message resurrect or freeze a state", () => {
    let st = chatReducer(createInitialChatState(), {
      kind: "state",
      status: "idle",
      prompt: null,
    });
    st = chatReducer(st, {
      kind: "message",
      uuid: "m1",
      ts: "2026-08-17T10:00:00Z",
      role: "assistant",
      text: "fertig",
      model: null,
      sidechain: false,
    });

    // Messages carry no status claim; the probe stays the only source.
    expect(st.state?.status).toBe("idle");
  });
});


// ── /clear: the rollover IS the confirmation (operator finding 2026-08-19) ──

describe("echoes answered by a session rollover", () => {
  const echo = (text: string) => ({ id: "e1", text, sentAt: 0, status: "pending" as const });

  it("retires a /clear echo — its confirmation can never appear in the new file", () => {
    const out = retireEchoesAnsweredByRollover([echo("/clear")]);
    expect(out).toEqual([]);
  });

  it("keeps a normal message — a rollover for another reason must not fake delivery", () => {
    // Recycler respawn or auto-compact of the CLI roll the file too;
    // ticking off there would be a lie (rollover hardness from R14a).
    const echoes = [echo("mach bitte X")];
    expect(retireEchoesAnsweredByRollover(echoes)).toBe(echoes);
  });

  it("recognises the command regardless of case and trailing args", () => {
    expect(isSessionClearingCommand("  /CLEAR  ")).toBe(true);
    expect(isSessionClearingCommand("/clear now")).toBe(true);
    // /new opens a fresh session too (headless agents: daemon new_session)
    expect(isSessionClearingCommand("/new")).toBe(true);
    // /compact condenses WITHIN the session — no rollover proof.
    expect(isSessionClearingCommand("/compact")).toBe(false);
    expect(isSessionClearingCommand("please run /clear")).toBe(false);
  });
});

describe("todo snapshot — own slot, newest wins", () => {
  const snap = (uuid: string, ts: string, done: number): TodoEvent => ({
    kind: "todo",
    uuid,
    ts,
    source: "TodoWrite",
    items: [
      { content: "a", status: done >= 1 ? "completed" : "in_progress" },
      { content: "b", status: done >= 2 ? "completed" : "pending" },
    ],
  });

  it("stores the snapshot outside the timeline", () => {
    const state = chatReducer(createInitialChatState(), snap("u1", "2026-10-12T09:00:00.000Z", 0));
    expect(state.todos?.uuid).toBe("u1");
    expect(state.events).toHaveLength(0);
  });

  it("a newer snapshot replaces, an older one (late history page) does not", () => {
    let state = chatReducer(createInitialChatState(), snap("u2", "2026-10-12T09:05:00.000Z", 1));
    state = chatReducer(state, snap("u1", "2026-10-12T09:00:00.000Z", 0));
    expect(state.todos?.uuid).toBe("u2");
    state = chatReducer(state, snap("u3", "2026-10-12T09:06:00.000Z", 2));
    expect(state.todos?.uuid).toBe("u3");
  });

  it("a task run's snapshot pushed by the backend fills the agent's panel", () => {
    let state = chatReducer(createInitialChatState(), snap("chat", "2026-10-12T09:00:00.000Z", 0));
    state = chatReducer(state, { ...snap("task", "2026-10-12T09:02:00.000Z", 1), taskId: "t-1" });
    expect(state.todos?.taskId).toBe("t-1");
    expect(state.todos?.items[0].status).toBe("completed");
  });

  it("is cleared on session_changed", () => {
    let state = chatReducer(createInitialChatState(), snap("u1", "2026-10-12T09:00:00.000Z", 0));
    state = chatReducer(state, { kind: "session_changed" });
    expect(state.todos).toBeNull();
  });
});


describe("Live-Werkzeugausgabe (tool_output) — eigenes Fach je Werkzeugaufruf", () => {
  function out(toolUseId: string, text: string, ts = "2026-10-12T16:18:08Z"): ToolOutputEvent {
    return { kind: "tool_output", uuid: null, ts, toolUseId, text };
  }

  it("keeps the newest output of a running tool, never in the timeline", () => {
    let st = chatReducer(createInitialChatState(), tool("u1", "call_bash_1", { name: "bash", title: "$ make" }));
    st = chatReducer(st, out("call_bash_1", "step 1"));
    st = chatReducer(st, out("call_bash_1", "step 1\nstep 2"));
    expect(st.toolOutputs["call_bash_1"].text).toBe("step 1\nstep 2");
    expect(st.events).toHaveLength(1);
  });

  it("the result of the tool replaces the live output", () => {
    let st = chatReducer(createInitialChatState(), tool("u1", "call_bash_1"));
    st = chatReducer(st, out("call_bash_1", "step 1"));
    st = chatReducer(st, tool("u1", "call_bash_1", { result: "step 1\nstep 2\nWall time: 5.02 seconds" }));
    expect(st.toolOutputs["call_bash_1"]).toBeUndefined();
  });

  it("a late output after the result is discarded (two files, no ordering)", () => {
    let st = chatReducer(createInitialChatState(), tool("u1", "call_bash_1", { result: "fertig" }));
    st = chatReducer(st, out("call_bash_1", "step 1"));
    expect(st.toolOutputs["call_bash_1"]).toBeUndefined();
  });

  it("an idle agent and a session switch clear the compartment", () => {
    let st = chatReducer(createInitialChatState(), tool("u1", "t1"));
    st = chatReducer(st, out("t1", "x"));
    const idle: StateEvent = { kind: "state", status: "idle", prompt: null };
    expect(chatReducer(st, idle).toolOutputs).toEqual({});
    const rollover: SessionChangedEvent = { kind: "session_changed" };
    expect(chatReducer(st, rollover).toolOutputs).toEqual({});
    // Review Z3: the chat at rest while a task runs counts the same.
    for (const status of ["task_working", "waiting_model"] as const) {
      expect(chatReducer(st, { kind: "state", status, prompt: null }).toolOutputs).toEqual({});
    }
    // A question or an approval belongs to a running chat turn: kept.
    expect(chatReducer(st, { kind: "state", status: "permission_prompt", prompt: null }).toolOutputs)
      .toEqual(st.toolOutputs);
  });

  it("Seed: history tool with result before buffered live output -> nothing stale", () => {
    const done = tool("u1", "t1", { result: "ok" });
    let st = createInitialChatState();
    for (const ev of seedSequence([done], [out("t1", "alt")])) st = chatReducer(st, ev);
    expect(st.toolOutputs).toEqual({});
  });
});

describe("sendAwaitsAnswer — 'Sent…' only for a send from rest (operator finding 29.11.2026)", () => {
  it("a send from rest waits for the first sign of the turn", () => {
    expect(sendAwaitsAnswer(false)).toBe(true);
  });
  it("a send into a running turn does not cover the working agent", () => {
    expect(sendAwaitsAnswer(true)).toBe(false);
  });
});
