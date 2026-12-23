import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { joined, lineDiff } from "../lineDiff";
import { EMPTY, reduce, visibleEntries, type ChatStore } from "../store";
import { testSummary, wholeChange } from "../steps";
import { buildTimeline, type MessageItem, type TurnItem } from "../timeline";
import type { StreamFrame } from "../transport";
import type { ChatEntry, EntryEvent, LivePart } from "../types";
import { FakeServer, answer, command, said, stamp, state, thought, turn } from "./fakeServer";

const RECORDED = join(__dirname, "../__fixtures__/recorded");
type Recorded = { name: string; frames: ({ entry: ChatEntry } | { live: { parts: LivePart[] } })[] };
const recordings = readdirSync(RECORDED).map((f) => JSON.parse(readFileSync(join(RECORDED, f), "utf8")) as Recorded);

/** Small deterministic generator, so a red run can be repeated. */
function random(seed: number) {
  let s = seed;
  return (n: number) => {
    s = (s * 1103515245 + 12345) & 0x7fffffff;
    return s % n;
  };
}

const apply = (s: ChatStore, f: StreamFrame): ChatStore => (f.type === "ping" ? s : reduce(s, f));
const load = (server: FakeServer): ChatStore => reduce(EMPTY, { type: "newest", page: server.page() });
/** The stored part of the picture; growing text depends on when one looked. */
const picture = (s: ChatStore) => buildTimeline({ ...s, live: [], state: null });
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
  it("has the recordings", () => expect(recordings.length).toBeGreaterThan(40));

  it.each(recordings.map((r) => [r.name, r] as const))("%s: cut anywhere, doubled and late frames give the same picture", (_name, rec) => {
    for (let seed = 1; seed <= 15; seed++) {
      const rnd = random(seed);
      const server = new FakeServer();
      const client = flakyClient(server, rnd);
      for (const f of rec.frames) {
        if ("live" in f) continue;
        server.write(f.entry.key, f.entry.event, f.entry);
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
        else if (what < 4 && ids.length) server.write(ids[rnd(ids.length)], command(`${i}`, "done"));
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

  it("takes a state with the same rev, because time alone can change it, and no older one", () => {
    const server = new FakeServer();
    server.state = state(5, { working: "yes" });
    let s = load(server);
    s = reduce(s, { type: "state", state: state(5, { working: "unknown" }) });
    expect(s.state?.working).toBe("unknown");
    expect(reduce(s, { type: "state", state: state(4) }).state?.working).toBe("unknown");
  });
});

describe("turns", () => {
  const chat = () => {
    const server = new FakeServer();
    server.write("turn:T1", turn("running", { message: "id1" }), { turn: "T1" });
    server.write("m1", said("fix it", "id1"), { turn: "T1" });
    return server;
  };

  it("the message stands before the turn it began, although its place is a moment behind", () => {
    expect(buildTimeline(load(chat())).items.map((i) => i.key)).toEqual(["m1", "turn:T1"]);
  });

  it("a message sent again stands at its new attempt; one that had begun to work stays where it was", () => {
    const server = chat();
    server.write("turn:T1", turn("ended", { message: "id1", reason: "interrupted" }));
    server.write("turn:T2", turn("running", { message: "id1", attempt: 2 }), { turn: "T2" });
    expect(buildTimeline(load(server)).items.map((i) => i.key)).toEqual(["m1", "turn:T2"]);
    server.write("s", command("look around", "done"), { turn: "T1" });
    expect(buildTimeline(load(server)).items.map((i) => i.key)).toEqual(["m1", "turn:T1", "turn:T2"]);
  });

  it("runs exactly while the turn entry says so", () => {
    const server = chat();
    expect(turns(load(server))[0].turn?.status).toBe("running");
    server.write("a", answer("all done"), { turn: "T1" });
    expect(buildTimeline(load(server)).since).not.toBeNull();
    server.write("turn:T1", turn("ended"));
    expect(buildTimeline(load(server))).toMatchObject({ since: null, working: "no", work: null });
  });

  it("a sub-agent step that reports done and then running again runs again", () => {
    const server = chat();
    const step = () => turns(load(server))[0].steps[0].status;
    server.write("s", command("look around", "running"), { turn: "T1" });
    const done = server.write("s", command("look around", "done"));
    expect(step()).toBe("done");
    server.write("s", command("look around", "running"));
    expect(step()).toBe("running");
    // the first "done" once more, late
    expect(turns(reduce(load(server), { type: "entry", entry: done }))[0].steps[0].status).toBe("running");
    server.write("s", command("look around", "done"));
    expect(step()).toBe("done");
  });

  it("the recorded sub-agent: running, done, running again, and not running after the end", () => {
    const rec = recordings.find((r) => r.name === "10-subagent")!;
    const server = new FakeServer();
    const states: string[] = [];
    for (const f of rec.frames) {
      if ("live" in f) continue;
      server.write(f.entry.key, f.entry.event, f.entry);
      const now = turns(load(server)).flatMap((t) => t.steps).find((s) => s.name === "task")?.status;
      if (now && now !== states.at(-1)) states.push(now);
    }
    expect(states).toEqual(["running", "done", "running", "unfinished"]);
  });

  it("nothing of a turn looks alive after its end, however the entries stand, unless the state says so", () => {
    // Seen live: "1 helper working" for ever after Stop with a running sub-agent.
    const server = chat();
    const helpers = [{ id: "H", status: "running" }];
    server.write("tool:T1:c", command("start a helper", "running", { tool_kind: "other", helpers }), { turn: "T1" });
    server.write("tool:T1:d", command("sleep 300", "running"), { turn: "T1" });
    const look = () => turns(load(server))[0].steps.map((s) => [s.status, s.helpers?.[0].status]);
    expect(look()).toEqual([["running", "running"], ["running", undefined]]);
    server.write("turn:T1", turn("ended", { reason: "cancelled" }));
    expect(look()).toEqual([["unfinished", "silent"], ["unfinished", undefined]]);
    expect(buildTimeline(load(server))).toMatchObject({ helpers: 0, work: null, working: "no" });
    server.state = state(1, { working: "yes", background: { running: 1, steps: ["tool:T1:c"] } });
    expect(look()).toEqual([["running", "running"], ["unfinished", undefined]]);
    expect(buildTimeline(load(server))).toMatchObject({ helpers: 1, work: "background", working: "yes" });
  });

  it.each(recordings.map((r) => [r.name, r] as const))("%s: at the end no step and no helper looks alive", (_n, rec) => {
    const server = new FakeServer();
    for (const f of rec.frames) if ("entry" in f) server.write(f.entry.key, f.entry.event, f.entry);
    for (const t of turns(load(server))) {
      if (t.turn?.status === "running") continue;
      expect(t.steps.filter((s) => s.status === "running" || s.status === "waiting" || s.helpers?.some((h) => h.status === "running"))).toEqual([]);
    }
  });

  it("text between steps joins the chain, the last text is the answer", () => {
    const server = chat();
    server.write("a1", answer("I look first."), { turn: "T1" });
    server.write("s", command("ls", "done"), { turn: "T1" });
    server.write("a2", answer("Fixed."), { turn: "T1" });
    const [t] = turns(load(server));
    expect(t.steps.map((s) => s.kind)).toEqual(["say", "command"]);
    expect(t.answers.map((a) => a.text)).toEqual(["Fixed."]);
  });

  it("a turn the harness began by itself needs no message, also beside another one", () => {
    const server = chat();
    server.write("turn:W", turn("running", { trigger: "harness" }), { turn: "W" });
    server.write("s1", command("a", "done"), { turn: "T1" });
    server.write("w1", answer("The helper is done."), { turn: "W" });
    const [a, b] = turns(load(server));
    expect([a.steps.length, b.answers.length]).toEqual([1, 1]);
    server.write("turn:T1", turn("ended"));
    expect(buildTimeline(load(server)).work).toBe("W");
  });

  it("steps from before turns existed stand open and claim nothing", () => {
    const server = new FakeServer();
    const old = { uuid: "u", ts: "" };
    server.write("m", { ...old, kind: "message", role: "user", text: "hi" } as unknown as EntryEvent);
    server.write("s", { ...old, kind: "tool", name: "bash", title: "$ make", result: null, status: "done", detail: {}, helpers: [{ id: "h", name: "x", agent: null, state: "working", durationMs: null }] } as unknown as EntryEvent);
    server.write("q", { ...old, kind: "elicitation", elicitationId: "e", message: "Which?", schema: { type: "object", properties: {} } } as unknown as EntryEvent);
    server.write("u", { ...old, kind: "usage", inputTokens: 1 } as unknown as EntryEvent);
    const [message, t] = buildTimeline(load(server)).items as [MessageItem, TurnItem];
    expect(message.text).toBe("hi");
    expect(t.turn).toBeNull();
    expect(t.steps.map((s) => [s.kind, s.object ?? s.text, s.status])).toEqual([["agent", "make", "unfinished"], ["ask", "Which?", "done"]]);
    expect(t.waiting).toEqual([]);
  });

  it("a page that begins inside a turn: that part waits for its header, or it is fetched when there is nothing else", () => {
    const server = chat();
    for (let i = 0; i < 5; i++) server.write(`s${i}`, command(`${i}`, "done"), { turn: "T1" });
    server.pageSize = 3;
    let s = load(server);
    expect(buildTimeline(s)).toMatchObject({ cut: true });
    server.write("turn:T2", turn("ended"), { turn: "T2" });
    server.write("b", answer("done"), { turn: "T2" });
    s = load(server);
    expect(buildTimeline(s)).toMatchObject({ cut: false, items: [{ key: "turn:T2" }] });
    s = reduce(s, { type: "older", page: server.page("s4") });
    s = reduce(s, { type: "older", page: server.page("s1") });
    expect(buildTimeline(s).items.map((i) => i.key)).toEqual(["m1", "turn:T1", "turn:T2"]);
    expect(turns(s)[0].steps).toHaveLength(5);
  });

  it("an unknown tool keeps its name; an unknown kind, a gap and a word from elsewhere are not swallowed", () => {
    const server = chat();
    server.write("s", { kind: "tool", tool_kind: "other", name: "frobnicate", title: "frobnicate: the thing", status: "done" }, { turn: "T1" });
    server.write("h", said("carry on", "x", { origin: "handoff" }));
    server.write("n", { kind: "hologram" } as unknown as EntryEvent);
    server.write("g", { kind: "gap", reason: "not_written", lost: 3 });
    const items = buildTimeline(load(server)).items;
    expect(turns(load(server))[0].steps[0]).toMatchObject({ kind: "tool", name: "frobnicate", object: "the thing" });
    expect(items.slice(2).map((i) => i.type === "note" && i.note.kind)).toEqual(["message", "other", "gap"]);
  });

  it("an open question of a running turn waits, and can open again", () => {
    const server = chat();
    const ask = (status: string) => ({ kind: "request", type: "question", status, message: "Which?" }) as EntryEvent;
    const waits = () => [buildTimeline(load(server)).waiting, turns(load(server))[0].steps[0].status];
    server.write("req:1", ask("open"), { turn: "T1" });
    expect(waits()).toEqual([true, "waiting"]);
    server.write("req:1", ask("answered"));
    expect(waits()).toEqual([false, "done"]);
    server.write("req:1", ask("open"));
    expect(waits()).toEqual([true, "waiting"]);
    server.write("turn:T1", turn("ended"));
    expect(waits()).toEqual([false, "unfinished"]);
  });
});

describe("the operator's message", () => {
  const status = (more?: (s: FakeServer) => void) => {
    const server = new FakeServer();
    server.write("m", said("go", "id1"));
    more?.(server);
    return messages(load(server))[0].status;
  };
  const ended = (more: object) => (s: FakeServer) => void s.write("t", turn("ended", { message: "id1", ...more }), { turn: "T" });

  it("offers another try when its turn broke, not when it was stopped", () => {
    expect(status().kind).toBe("sent");
    expect(status(ended({ reason: "error", code: "provider_error" }))).toMatchObject({ kind: "broken", code: "provider_error", newest: true, attempt: 1 });
    expect(status(ended({ reason: "cancelled" })).kind).toBe("sent");
    // stopped by the operator, only nobody could confirm it
    expect(status(ended({ reason: "error", code: "stop_incomplete" })).kind).toBe("sent");
    expect(status(ended({ code: "empty_turn" }))).toEqual({ kind: "empty", newest: true });
  });

  it("a second attempt that runs clears the complaint", () => {
    expect(status((s) => {
      ended({ reason: "error" })(s);
      s.write("t2", turn("running", { message: "id1", attempt: 2 }), { turn: "T2" });
    }).kind).toBe("sent");
  });

  it("waiting ones come from the state, behind everything, and only until they have an entry", () => {
    const server = new FakeServer();
    server.write("a", answer("earlier"), { turn: null });
    const waiting = (st: "queued" | "starting" | "lost") => ({ messageId: "q1", state: st, origin: "operator" as const, text: "later" });
    server.state = state(1, { queue: [waiting("queued"), { ...waiting("queued"), messageId: "n", origin: "nudge" }] });
    expect(messages(load(server)).map((m) => [m.text, m.status.kind])).toEqual([["later", "queued"]]);
    expect(buildTimeline(load(server)).items.at(-1)).toMatchObject({ type: "note", note: { origin: "nudge" }, waits: { messageId: "n" } });
    expect(buildTimeline(load(server)).messageIds.has("q1")).toBe(true);
    server.write("msg:q1", said("later", "q1"));
    expect(messages(load(server)).map((m) => m.status.kind)).toEqual(["sent"]);
  });
});

describe("the state document", () => {
  const running = () => {
    const server = new FakeServer();
    server.write("turn:T", turn("running"), { turn: "T" });
    return server;
  };

  it("without one nothing is claimed beyond the turn entries", () => {
    expect(buildTimeline(load(new FakeServer()))).toMatchObject({ working: "no", work: null, stopUnconfirmed: false, helpers: 0 });
    expect(buildTimeline(load(running()))).toMatchObject({ working: "yes", work: "T" });
  });

  it("says when nobody has heard of a turn: neither working nor done, and it can still be stopped", () => {
    const server = running();
    server.state = state(1, { working: "unknown", canStop: "unknown" });
    expect(buildTimeline(load(server))).toMatchObject({ working: "unknown", work: "T" });
  });

  it("says that a stop could not be confirmed", () => {
    const server = new FakeServer();
    server.state = state(1, { working: "unknown", lastStop: { turn: "T", outcome: "incomplete" } });
    expect(buildTimeline(load(server)).stopUnconfirmed).toBe(true);
    server.state = state(2, { lastStop: { turn: "T", outcome: "unknown" } });
    expect(buildTimeline(load(server)).stopUnconfirmed).toBe(false);
  });
});

describe("the half-written answer", () => {
  const running = () => {
    const server = new FakeServer();
    server.write("turn:T", turn("running"), { ts: stamp(2), turn: "T" });
    return server;
  };
  const part = (key: string, event: EntryEvent, n: number): LivePart => ({ key, turn: "T", ts: stamp(n), event });
  const live = (s: ChatStore, ...parts: LivePart[]) => reduce(s, { type: "live", parts });

  it("grows under the key of its entry and gives way to it", () => {
    const server = running();
    let s = live(load(server), part("e:T:1", thought("hm"), 3), part("e:T:2", answer("Hello wor"), 4));
    expect(turns(s)[0]).toMatchObject({ steps: [{ key: "e:T:1", growing: true, status: "running" }], answers: [{ key: "e:T:2", text: "Hello wor", growing: true, id: null }] });
    s = reduce(s, { type: "entry", entry: server.write("e:T:2", answer("Hello world."), { ts: stamp(4), turn: "T" }) });
    s = live(s, part("e:T:2", answer("Hello wor"), 4)); // a late frame
    expect(turns(s)[0].answers).toEqual([{ key: "e:T:2", text: "Hello world.", growing: false, id: "e:T:2", nativeRef: null }]);
  });

  it("is gone when its turn is over, whatever arrives late", () => {
    const server = running();
    server.write("turn:T", turn("ended", { reason: "cancelled" }));
    expect(turns(live(load(server), part("e:T:1", answer("half"), 8)))[0]).toMatchObject({ answers: [], steps: [] });
  });

  it("stands in its place, before a step that began later", () => {
    const server = running();
    server.write("tool:T:c", command("make", "running"), { ts: stamp(6), turn: "T" });
    const s = live(load(server), part("e:T:1", thought("first"), 5));
    expect(turns(s)[0].steps.map((x) => x.key)).toEqual(["e:T:1", "tool:T:c"]);
  });

  it("shows a running step's newest output, and only while it runs", () => {
    const server = running();
    server.write("tool:T:c", command("make", "running"), { turn: "T" });
    const newest = part("tool:T:c", command("make", "running", { result: "50 %" }), 5);
    let s = live(load(server), newest);
    expect(turns(s)[0].steps[0]).toMatchObject({ output: "50 %", status: "running" });
    s = reduce(s, { type: "entry", entry: server.write("tool:T:c", command("make", "done", { result: "built" })) });
    expect(turns(s)[0].steps[0]).toMatchObject({ output: "built", status: "done" });
  });

  it.each(recordings.map((r) => [r.name, r] as const))("%s: what grows is never beside its own entry", (_n, rec) => {
    const server = new FakeServer();
    let s = load(server);
    for (const f of rec.frames) {
      s = "live" in f ? live(s, ...f.live.parts) : reduce(s, { type: "entry", entry: server.write(f.entry.key, f.entry.event, f.entry) });
      const keys = turns(s).flatMap((t) => [...t.steps, ...t.answers]).map((x) => x.key);
      expect(new Set(keys).size).toBe(keys.length);
    }
  });
});

describe("changes", () => {
  const edit = (oldText: string | null, newText: string) => ({ path: "/w/a.ts", oldText, newText });

  it("compares like git does", () => {
    const d = lineDiff(edit("a\nb\nc\nd\ne\nf\n", "a\nb\nC\nd\ne\nf\ng\n"))!;
    expect([d.additions, d.deletions]).toEqual([2, 1]);
    expect(d.lines.map((l) => l.t)).toEqual(["hunk", "ctx", "ctx", "del", "add", "ctx", "ctx", "ctx", "add"]);
    expect(lineDiff(edit(null, "x\ny\n"))).toMatchObject({ additions: 2, deletions: 0 });
    expect(lineDiff(edit("same", "same"))).toBeNull();
  });

  it("random texts: the lines rebuild both sides", () => {
    for (let seed = 1; seed <= 300; seed++) {
      const rnd = random(seed);
      const text = () => Array.from({ length: rnd(14) }, () => "abcd"[rnd(4)]);
      const [a, b] = [text(), text()];
      const d = lineDiff(edit(a.join("\n"), b.join("\n")));
      if (!d) {
        expect(a).toEqual(b);
        continue;
      }
      // With so little text everything changed is in the lines.
      expect(b.length - a.length).toBe(d.additions - d.deletions);
      const rest = (list: string[], t: "add" | "del") => {
        const left = [...list];
        for (const l of d.lines.filter((x) => x.t === t)) expect(left.splice(left.indexOf(l.text), 1)).toEqual([l.text]);
        return left.sort();
      };
      expect(rest(a, "del")).toEqual(rest(b, "add"));
    }
  });

  it("several edits of a file are one change only when they join up", () => {
    const [one, two] = [edit("1\n", "2\n"), edit("2\n", "3\n4\n")];
    expect(wholeChange({ path: "a", edits: [one, two] })).toMatchObject({ additions: 2, deletions: 1 });
    expect(joined([one, edit("9\n", "3\n")])).toBeNull();
  });

  it("counts tests only from an unmistakable line", () => {
    expect(testSummary("Tests  23 passed (23)")).toEqual({ passed: 23, total: 23 });
    expect(testSummary("===== 4 passed, 1 warning in 0.12s =====")).toEqual({ passed: 4, total: 4 });
    for (const text of ["Tests  1 failed | 22 passed (23)", "1 failed, 3 passed in 1s", "23 passed", null]) expect(testSummary(text)).toBeNull();
  });
});

it("a message and an answer name their entry; what is no entry yet names none", () => {
  const server = new FakeServer();
  server.write("msg:a", said("go", "a"));
  Object.assign(server.entries.get("msg:a")!, { nativeRef: "line-7" });
  server.write("t", turn("running", { message: "a" }), { turn: "T" });
  server.write("e", answer("done"), { turn: "T" });
  server.state = state(1, { queue: [{ messageId: "b", origin: "operator", state: "queued", text: "later" }] });
  const items = buildTimeline(load(server)).items;
  expect(items).toMatchObject([
    { type: "message", id: "msg:a", nativeRef: "line-7" },
    { type: "turn", answers: [{ id: "e", nativeRef: null }] },
    { type: "message", text: "later", id: null },
  ]);
});
