import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { EMPTY, reduce, visibleEntries, type ChatStore } from "../store";
import { buildTimeline, type MessageItem, type TurnItem } from "../timeline";
import type { StreamFrame } from "../transport";
import type { ChatEntry, EntryEvent, VolatileEvent } from "../types";
import { FakeServer, answer, said, stamp, thought, tool, turn } from "./fakeServer";

const RECORDED = join(__dirname, "../__fixtures__/recorded");
type Recorded = { name: string; frames: ({ entry: ChatEntry } | { volatile: VolatileEvent })[] };
const recordings = readdirSync(RECORDED).map((f) => JSON.parse(readFileSync(join(RECORDED, f), "utf8")) as Recorded);

/** Small deterministic generator, so a red run can be repeated. */
function random(seed: number) {
  let s = seed;
  return (n: number) => {
    s = (s * 1103515245 + 12345) & 0x7fffffff;
    return s % n;
  };
}

const apply = (s: ChatStore, f: StreamFrame): ChatStore => (f.type === "ping" ? s : reduce(s, f.type === "volatile" ? { type: "volatile", event: f.event } : f));
const load = (server: FakeServer): ChatStore => reduce(EMPTY, { type: "newest", page: server.page() });
/** The stored part of the picture; growing text depends on when one looked. */
const picture = (s: ChatStore) => buildTimeline({ ...s, answer: null, thinking: null, outputs: new Map(), state: null });
const turns = (s: ChatStore) => buildTimeline(s).items.filter((i): i is TurnItem => i.type === "turn");
const messages = (s: ChatStore) => buildTimeline(s).items.filter((i): i is MessageItem => i.type === "message");

/** Connects, takes a random part of what the server sends, breaks off, and
 *  delivers old frames again at any time. Reloads when told to. */
function flakyClient(server: FakeServer, rnd: (n: number) => number) {
  let s = load(server);
  const seen: StreamFrame[] = [];
  const settle = () => {
    if (s.mustReload) s = load(server);
  };
  return {
    look(complete = false) {
      settle();
      const frames = server.catchUp(s.rev);
      const upTo = complete ? frames.length : rnd(frames.length + 1);
      for (const f of frames.slice(0, upTo)) {
        s = apply(s, f);
        if (f.type === "entry") seen.push(f);
        if (rnd(3) === 0) s = apply(s, f);
        if (seen.length && rnd(3) === 0) s = apply(s, seen[rnd(seen.length)]);
      }
      if (complete && s.mustReload) s = load(server);
    },
    get store() {
      return s;
    },
  };
}

describe("catching up", () => {
  it("has the recordings", () => expect(recordings.length).toBeGreaterThan(25));

  it.each(recordings.map((r) => [r.name, r] as const))("%s: cut anywhere, doubled and late frames give the same picture", (_name, rec) => {
    for (let seed = 1; seed <= 15; seed++) {
      const rnd = random(seed);
      const server = new FakeServer();
      const client = flakyClient(server, rnd);
      for (const f of rec.frames) {
        if ("volatile" in f) continue;
        server.write(f.entry.id, f.entry.event, { ts: f.entry.ts, turnId: f.entry.turnId });
        if (rnd(4) === 0) client.look();
      }
      client.look(true);
      expect(picture(client.store)).toEqual(picture(load(server)));
    }
  });

  it("random writes, deletions and late imports: never an entry too many or too few", () => {
    for (let seed = 1; seed <= 200; seed++) {
      const rnd = random(seed);
      const server = new FakeServer();
      const client = flakyClient(server, rnd);
      for (let i = 0; i < 60; i++) {
        const ids = [...server.entries.keys()];
        const what = rnd(10);
        if (what === 0 && ids.length) server.remove(ids[rnd(ids.length)]);
        else if (what < 4 && ids.length) server.write(ids[rnd(ids.length)], tool(`$ ${i}`, "done"));
        // a late import: an old time with a new seq
        else server.write(`e${i}`, thought(`${i}`), { ts: stamp(what === 9 ? rnd(30) : 100 + i) });
        if (rnd(3) === 0) client.look();
      }
      client.look(true);
      client.look(true);
      expect(visibleEntries(client.store)).toEqual(server.sorted());
    }
  });

  it("holds the rev of the last entry it took, so a cut costs no second delivery", () => {
    const server = new FakeServer();
    const s = load(server);
    const e = server.write("a", thought("1"));
    expect(reduce(s, { type: "entry", entry: e }).rev).toBe(e.rev);
  });

  it("sorts by time, then arrival; an entry without a time comes last", () => {
    const server = new FakeServer();
    server.write("late", thought("c"), { ts: stamp(9) });
    server.write("none", thought("d"), { ts: null });
    server.write("old", thought("a"), { ts: stamp(1) });
    server.write("same", thought("b"), { ts: stamp(1) });
    expect(visibleEntries(load(server)).map((e) => e.id)).toEqual(["old", "same", "late", "none"]);
  });

  it("a frame from before the last reset does not bring a deleted entry back", () => {
    const server = new FakeServer();
    const ghost = server.write("x", thought("gone"));
    server.write("y", thought("stays"));
    server.remove("x");
    const s = reduce(load(server), { type: "entry", entry: ghost });
    expect(visibleEntries(s).map((e) => e.id)).toEqual(["y"]);
  });

  it("an older page does not move the held rev, and a reset seen there reloads", () => {
    const server = new FakeServer();
    for (let i = 0; i < 6; i++) server.write(`e${i}`, thought(`${i}`));
    server.pageSize = 3;
    const s = load(server);
    server.write("e5", thought("new"));
    const older = reduce(s, { type: "older", page: server.page("e3") });
    expect(older.rev).toBe(s.rev);
    expect(visibleEntries(older)).toHaveLength(6);
    server.remove("e0");
    expect(reduce(s, { type: "older", page: server.page("e3") }).mustReload).toBe(true);
  });

  it("a changed entry before the loaded part waits for its page and keeps its newest text", () => {
    const server = new FakeServer();
    for (let i = 0; i < 6; i++) server.write(`e${i}`, thought(`${i}`));
    server.pageSize = 3;
    let s = load(server);
    const stale = server.page("e3");
    s = reduce(s, { type: "entry", entry: server.write("e1", thought("changed")) });
    expect(visibleEntries(s).map((e) => e.id)).toEqual(["e3", "e4", "e5"]);
    s = reduce(s, { type: "older", page: stale });
    expect(visibleEntries(s).map((e) => (e.event as { text: string }).text)).toEqual(["0", "changed", "2", "3", "4", "5"]);
  });
});

describe("turns", () => {
  const chat = () => {
    const server = new FakeServer();
    server.write("m1", said("fix it", "id1"));
    server.write("t1", turn("T1", "running", { messageId: "id1" }), { turnId: "T1" });
    return server;
  };

  it("runs exactly while the turn entry says so", () => {
    const server = chat();
    expect(buildTimeline(load(server)).running?.turnId).toBe("T1");
    server.write("a", answer("all done"), { turnId: "T1" });
    expect(buildTimeline(load(server)).running?.turnId).toBe("T1");
    server.write("t1", turn("T1", "ended"));
    expect(buildTimeline(load(server)).running).toBeNull();
  });

  it("a sub-agent step that reports done and then running again runs again", () => {
    const server = chat();
    const step = () => turns(load(server))[0].steps[0].status;
    server.write("s", tool("task: look around", "running"), { turnId: "T1" });
    const done = server.write("s", tool("task: look around", "done"));
    expect(step()).toBe("done");
    server.write("s", tool("task: look around", "running"));
    expect(step()).toBe("running");
    // the first "done" once more, late
    expect(turns(reduce(load(server), { type: "entry", entry: done }))[0].steps[0].status).toBe("running");
    server.write("s", tool("task: look around", "done"));
    expect(step()).toBe("done");
  });

  it("the recorded sub-agent: running, done, running again, and no spinner after the end", () => {
    const rec = recordings.find((r) => r.name === "10-subagent")!;
    const server = new FakeServer();
    const states: string[] = [];
    for (const f of rec.frames) {
      if ("volatile" in f) continue;
      server.write(f.entry.id, f.entry.event, { ts: f.entry.ts, turnId: f.entry.turnId });
      const now = turns(load(server))[0]?.steps[0]?.status;
      if (now && now !== states.at(-1)) states.push(now);
    }
    expect(states).toEqual(["running", "done", "running", "open"]);
  });

  it("a step without an end is not called done when the turn is over", () => {
    const server = chat();
    server.write("s", tool("$ sleep 300", "running"), { turnId: "T1" });
    server.write("t1", turn("T1", "ended", { reason: "cancelled" }));
    expect(turns(load(server))[0].steps[0].status).toBe("open");
  });

  it("a helper that works on after the answer runs only if the server names it", () => {
    const server = chat();
    server.write("s", tool("Agent: look", "running", { toolUseId: "h1" }), { turnId: "T1" });
    server.write("t1", turn("T1", "ended"));
    const shown = (toolUseIds?: string[]) => {
      server.state = { rev: 1, background: { running: 1, toolUseIds } };
      return turns(load(server))[0].steps[0].status;
    };
    expect([shown(), shown(["h1"])]).toEqual(["open", "running"]);
  });

  it("text between steps joins the chain, the last text is the answer", () => {
    const server = chat();
    server.write("a1", answer("I look first."), { turnId: "T1" });
    server.write("s", tool("Read a.ts", "done", { name: "read" }), { turnId: "T1" });
    server.write("a2", answer("Fixed."), { turnId: "T1" });
    const [t] = turns(load(server));
    expect(t.steps.map((s) => s.kind)).toEqual(["say", "read"]);
    expect(t.answers.map((a) => a.text)).toEqual(["Fixed."]);
  });

  it("keeps the steps of two turns apart and a waiting message below both", () => {
    const server = chat();
    server.write("m2", said("and then this", "id2", { delivery: { state: "queued" } }));
    server.write("s1", tool("$ a", "done"), { turnId: "T1" });
    const s = load(server);
    expect(buildTimeline(s).items.map((i) => i.key)).toEqual(["m1", "turn:T1", "m2"]);
    expect(messages(s)[1].status.kind).toBe("queued");
  });

  it("steps from before turns existed stand open and claim nothing", () => {
    const server = new FakeServer();
    server.write("m", said("hi", "x"));
    server.write("s", tool("$ a", "running"));
    const [t] = turns(load(server));
    expect(t.turn).toBeNull();
    expect(t.steps[0].status).toBe("open");
  });

  it("asks for older entries when the page begins inside a turn", () => {
    const server = chat();
    for (let i = 0; i < 5; i++) server.write(`s${i}`, tool(`$ ${i}`, "done"), { turnId: "T1" });
    server.pageSize = 3;
    const s = load(server);
    expect(buildTimeline(s).cut).toBe(true);
    expect(buildTimeline(s).running).toBeNull();
    expect(buildTimeline(reduce(reduce(s, { type: "older", page: server.page("s2") }), { type: "older", page: { ...server.page("m1") } })).cut).toBe(false);
  });

  it("an unknown tool keeps its name, an unknown entry is not swallowed", () => {
    const server = chat();
    server.write("s", tool("frobnicate: the thing", "done", { name: "frobnicate" }), { turnId: "T1" });
    server.write("n", { kind: "hologram" } as unknown as EntryEvent);
    const items = buildTimeline(load(server)).items;
    expect((items[1] as TurnItem).steps[0]).toMatchObject({ kind: "tool", lead: "frobnicate", object: "the thing" });
    expect(items[2]).toMatchObject({ type: "note", event: { kind: "unknown", name: "hologram" } });
  });

  it("adds up a file only when it was edited once", () => {
    const server = chat();
    const diff = (path: string, additions: number) => ({ diffs: [{ path, kind: "edit", lines: [], additions, deletions: 1, truncated: false }] });
    server.write("s1", tool("Edit a.ts", "done", diff("a.ts", 3)), { turnId: "T1" });
    server.write("s2", tool("Edit b.ts", "done", diff("b.ts", 1)), { turnId: "T1" });
    server.write("s3", tool("Edit b.ts", "done", diff("b.ts", 2)), { turnId: "T1" });
    server.write("s4", tool("Edit c.ts", "error", diff("c.ts", 9)), { turnId: "T1" });
    expect(turns(load(server))[0].files.map((f) => [f.path, f.stats])).toEqual([["a.ts", { additions: 3, deletions: 1 }], ["b.ts", null]]);
  });
});

describe("the operator's message", () => {
  const status = (over: object, more?: (s: FakeServer) => void) => {
    const server = new FakeServer();
    server.write("m", said("go", "id1", over));
    more?.(server);
    return messages(load(server))[0].status;
  };

  it("is read from its delivery state and its turn", () => {
    expect(status({}).kind).toBe("sent");
    expect(status({ delivery: { state: "queued" } }).kind).toBe("starting");
    expect(status({ delivery: { state: "lost" } }).kind).toBe("lost");
    expect(status({ delivery: { state: "handed_over" } }).kind).toBe("sent");
  });

  it("offers another try when its turn broke, not when it was stopped", () => {
    const ended = (reason: string) => (s: FakeServer) => void s.write("t", turn("T", "ended", { reason, messageId: "id1", detail: "model gone" }), { turnId: "T" });
    expect(status({}, ended("error"))).toMatchObject({ kind: "broken", detail: "model gone", newest: true, attempt: 1 });
    expect(status({}, ended("cancelled")).kind).toBe("sent");
  });

  it("reads the daemon's own words for the end of a message", () => {
    const ended = (reason: string) => status({ delivery: { state: "ended", reason, attempt: 2 } });
    for (const fine of ["answered", "cancelled", "withdrawn"]) expect(ended(fine).kind).toBe("sent");
    expect(ended("empty_turn")).toEqual({ kind: "empty", newest: true });
    expect(ended("process_exit")).toMatchObject({ kind: "broken", detail: "process_exit", attempt: 2 });
  });

  it("a second attempt that runs clears the complaint", () => {
    const s = status({}, (server) => {
      server.write("t", turn("T", "ended", { reason: "error", messageId: "id1" }), { turnId: "T" });
      server.write("t2", turn("T2", "running", { messageId: "id1" }), { turnId: "T2" });
    });
    expect(s.kind).toBe("sent");
  });
});

describe("growing text", () => {
  const running = () => {
    const server = new FakeServer();
    server.write("m", said("go", "id1"), { ts: stamp(1) });
    server.write("t", turn("T", "running", { messageId: "id1" }), { ts: stamp(2), turnId: "T" });
    return server;
  };
  const preview = (text: string, n: number, block?: "thinking"): VolatileEvent => ({ kind: "preview", uuid: null, ts: stamp(n), text, source: "acp", ...(block ? { block } : {}) });
  const live = (s: ChatStore, e: VolatileEvent) => reduce(s, { type: "volatile", event: e });

  it("shows the newest snapshot, and nothing of it once the text is stored", () => {
    const server = running();
    let s = live(live(load(server), preview("Hel", 3)), preview("Hello wor", 4));
    s = live(s, preview("Hel", 3));
    expect(turns(s)[0].answers).toEqual([{ key: "live:answer", text: "Hello wor", growing: true }]);
    s = reduce(s, { type: "entry", entry: server.write("a", answer("Hello world."), { ts: stamp(5), turnId: "T" }) });
    s = live(s, preview("Hello wor", 4));
    expect(turns(s)[0].answers).toEqual([{ key: "a", text: "Hello world.", growing: false }]);
  });

  it("is gone when no turn runs, whatever arrives late", () => {
    const server = running();
    server.write("t", turn("T", "ended", { reason: "cancelled" }));
    const s = live(live(load(server), preview("half", 8)), preview("hm", 8, "thinking"));
    expect(turns(s)[0]).toMatchObject({ answers: [], steps: [] });
  });

  it("shows a running thought as a step, and a tool's output only while it runs", () => {
    const server = running();
    server.write("s", tool("$ make", "running"), { ts: stamp(3), turnId: "T" });
    let s = live(load(server), { kind: "tool_output", uuid: null, ts: stamp(4), toolUseId: "$ make", text: "50 %" });
    s = live(s, preview("maybe", 5, "thinking"));
    expect(turns(s)[0].steps).toMatchObject([{ output: "50 %", status: "running" }, { kind: "think", text: "maybe", growing: true }]);
    s = reduce(s, { type: "entry", entry: server.write("s", tool("$ make", "done", { result: "built" })) });
    expect(turns(s)[0].steps[0]).toMatchObject({ output: "built", status: "done" });
  });
});
