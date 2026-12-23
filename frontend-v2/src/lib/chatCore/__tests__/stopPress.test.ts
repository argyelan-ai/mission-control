import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createOutbox, forgetUnsent } from "../outbox";
import { ChatSession, HIDDEN_MS } from "../session";
import { Refused, Unreachable, httpTransport, type Stop, type Transport } from "../transport";
import { FakeServer, state, turn } from "./fakeServer";

/** A Stop means what was there when it was pressed: no more, and no less. */
let server: FakeServer;
let ids: number;
let sessions: ChatSession[];
const stops: Stop[] = [];

beforeEach(() => {
  vi.useFakeTimers();
  server = new FakeServer();
  ids = 0;
  sessions = [];
  stops.length = 0;
  window.localStorage.clear();
  server.write("t", turn("running"), { turn: "T" });
});
afterEach(() => {
  for (const s of sessions.splice(0)) s.stop();
  vi.useRealTimers();
});

const tick = (ms = 20) => vi.advanceTimersByTimeAsync(ms);
const waits = (...of: string[]) => of.map((id) => ({ id, messageId: id, preview: id, origin: "operator", state: "queued" }) as never);
const queue = (...of: string[]) => server.say(state(server.nextRev - 1, { working: "yes", queue: waits(...of) }));
const reach = () => {
  if (!server.reachable) throw new Unreachable();
};

async function open(over: Partial<Transport> = {}, storage: Storage | null = window.localStorage): Promise<ChatSession> {
  const s = new ChatSession("c1", server.transport({
    cancel: async (stop) => {
      stops.push(stop);
      reach();
      return undefined;
    },
    ...over,
  }), { storage, online: () => true, newId: () => `id${++ids}` });
  sessions.push(s);
  s.start();
  await tick();
  return s;
}
const phaseOf = (s: ChatSession, text: string) => s.getSnapshot().outbox.find((i) => i.text === text)?.phase;

describe("what a stop concerns", () => {
  it("a message still on its way at the press belongs to it, and its words come back", async () => {
    let refuse: (e: unknown) => void = () => {};
    const retract = vi.fn(async () => undefined);
    const s = await open({ send: () => new Promise((_, no) => { refuse = no; }), retract });
    s.send("on its way");
    await tick(0);
    const id = s.getSnapshot().outbox[0].messageId;
    await s.cancel();
    expect(stops[0].own).toEqual([id]);
    await tick(100);
    expect(retract).toHaveBeenCalledWith(id);
    expect(phaseOf(s, "on its way")).toBe("returned");
    // Its request comes to its end only now: withdrawn, which is what was wanted.
    refuse(new Refused(409, "message_withdrawn"));
    await tick(100);
    expect(phaseOf(s, "on its way")).toBe("returned");
  });

  it("its request breaking off afterwards does not bring it back into the chat", async () => {
    let refuse: (e: unknown) => void = () => {};
    let give: (v: undefined) => void = () => {};
    const s = await open({ send: () => new Promise((_, no) => { refuse = no; }), retract: () => new Promise((yes) => { give = yes; }), message: async () => ({ delivery: null }) });
    s.send("on its way");
    await tick(0);
    void s.cancel();
    await tick(50);
    refuse(new Unreachable());
    await tick(50);
    give(undefined);
    await tick(50);
    expect(phaseOf(s, "on its way")).toBe("returned");
  });

  it("names the others it saw waiting; what is written after the press is in neither list, also when it goes out late", async () => {
    const s = await open();
    queue("other1");
    await tick();
    server.reachable = false;
    server.cut();
    await s.cancel();
    s.send("written after it");
    await tick(3_000);
    server.reachable = true;
    await tick(20_000);
    const later = s.getSnapshot().outbox.concat().map((i) => i.messageId);
    expect(stops.length).toBeGreaterThan(1);
    for (const stop of stops) {
      expect(stop).toMatchObject({ own: [], others: ["other1"] });
      expect([...stop.own, ...stop.others]).not.toEqual(expect.arrayContaining(later.length ? later : ["-"]));
    }
  });

  it("a message that waits already while its request is still under way is named once", async () => {
    const s = await open({ send: () => new Promise(() => {}) });
    s.send("both");
    await tick(0);
    queue("id1");
    await tick();
    await s.cancel();
    expect(stops[0]).toMatchObject({ own: ["id1"], others: [] });
  });

  it("the server gets both lists", async () => {
    const bodies: unknown[] = [];
    vi.stubGlobal("fetch", async (_: string, init: RequestInit) => (bodies.push(JSON.parse(String(init.body))), new Response("{}", { status: 202 })));
    await httpTransport("c").cancel({ stopId: "s", own: ["a"], others: ["b"], turn: "T" });
    vi.unstubAllGlobals();
    expect(bodies).toEqual([{ stopId: "s", takeBack: ["a"], others: ["b"], turn: "T" }]);
  });
});

describe("the turn that was seen at the press", () => {
  it("is named from the first try on, so that a late one ends nothing else", async () => {
    const s = await open({ cancel: async (stop) => { stops.push(stop); throw new Unreachable(); } });
    await s.cancel();
    expect(stops.map((x) => x.turn)).toEqual(["T", "T"]);
  });

  it("of several the one with a message is named: a stop of that one ends the others as well", async () => {
    server.write("own", turn("running", { trigger: "harness" }), { turn: "OWN" });
    const s = await open();
    await s.cancel();
    expect(stops[0].turn).toBe("T");
  });

  it("a helper that works on has none", async () => {
    server.write("t", turn("ended"));
    server.state = state(1, { working: "no", canStop: "yes", background: { running: 1, steps: [] } } as never);
    const s = await open();
    await s.cancel();
    expect(stops).toHaveLength(1);
    expect(stops[0].turn).toBeUndefined();
  });

  it.each([
    ["turn_over", null],
    ["turn_not_alone", { code: "turn_not_alone" }],
  ])("nothing was stopped (%s), and the words come back all the same", async (reason, notice) => {
    window.localStorage.setItem("chat.written..c1", JSON.stringify(["m1", "m2"]));
    const retract = vi.fn(async () => undefined);
    const s = await open({ retract, cancel: async () => ({ stopped: false, reason, withdrawn: [{ messageId: "m1", text: "m1 in full" }], kept: ["m2"] }) });
    queue("m1", "m2");
    await tick();
    await s.cancel();
    expect(s.getSnapshot()).toMatchObject({ stopping: null, stopHeld: null, stopOpen: null });
    expect(s.getSnapshot().outbox.map((i) => [i.text, i.phase])).toEqual([["m1 in full", "returned"]]);
    expect([...s.getSnapshot().kept]).toEqual(["m2"]);
    if (notice) expect(s.getSnapshot().notice).toMatchObject(notice);
    expect(retract).not.toHaveBeenCalled();
  });

  it("an older agent image says that the turn was over: that is no fault", async () => {
    const s = await open({ cancel: async () => { throw new Refused(409, "turn_over"); } });
    await s.cancel();
    expect(s.getSnapshot()).toMatchObject({ stopping: null, stopHeld: null, stopOpen: null, notice: null });
  });

  it("sent late, and the turn is not alone any more: that is said, and Stop is offered again", async () => {
    const s = await open({ cancel: async () => (reach(), { stopped: false, reason: "turn_not_alone", withdrawn: [], kept: [] }) });
    server.reachable = false;
    server.cut();
    await s.cancel();
    server.reachable = true;
    await tick(5_500);
    expect(s.getSnapshot()).toMatchObject({ stopping: null, stopHeld: null, notice: { code: "turn_not_alone" } });
  });

  it("an agent that cannot stop one turn alone: a fresh press goes once more without it", async () => {
    const s = await open({ cancel: async (stop) => { stops.push(stop); if (stop.turn) throw new Refused(409, "unsupported"); return undefined; } });
    await s.cancel();
    expect(stops.map((x) => x.turn)).toEqual(["T", undefined]);
    expect(stops[1].stopId).not.toBe(stops[0].stopId);
    expect(s.getSnapshot()).toMatchObject({ stopping: "T", notice: null });
  });

  it("but not when that took long: by then something else can run", async () => {
    const s = await open({ cancel: async (stop) => {
      stops.push(stop);
      await new Promise((r) => setTimeout(r, 12_000));
      throw new Refused(409, "unsupported");
    } });
    void s.cancel();
    await tick(13_000);
    expect(stops).toHaveLength(1);
    expect(s.getSnapshot()).toMatchObject({ stopping: null, stopOpen: "T", notice: { code: "stop_unanswered" } });
  });

  it("the server's word that nothing was stopped gets through", async () => {
    vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ stopped: false, reason: "turn_over", withdrawn: [], kept: [], lost: ["b"] }), { status: 200 }));
    const answer = await httpTransport("c").cancel({ stopId: "s", own: [], others: ["b"], turn: "T" });
    vi.unstubAllGlobals();
    expect(answer).toMatchObject({ stopped: false, reason: "turn_over" });
  });
});

it("what is lost already does not wait: it is not named to a stop", async () => {
  const s = await open();
  server.say(state(server.nextRev - 1, { working: "yes", queue: [...waits("w"), { messageId: "gone", preview: "gone", text: "gone", origin: "operator", state: "lost", reason: "cancelled" } as never, { messageId: "far", text: "far", origin: "handoff", state: "lost" } as never] }));
  await tick();
  await s.cancel();
  expect(stops[0].others).toEqual(["w"]);
});

describe("a stop that waits for a connection", () => {
  const press = async () => {
    const s = await open();
    server.reachable = false;
    server.cut();
    await s.cancel();
    return s;
  };

  it("survives a reload: the same stop goes out, for the same turn", async () => {
    (await press()).stop();
    server.reachable = true;
    const before = stops.length;
    const again = await open();
    expect(again.getSnapshot().stopHeld).toBe("T");
    await tick(10_000);
    expect(stops.slice(before)).toEqual([{ ...stops[0], turn: "T" }]);
    // It went out: another reload repeats nothing.
    again.stop();
    await open();
    await tick(10_000);
    expect(stops).toHaveLength(before + 1);
  });

  it("a reload while its request is under way loses nothing either", async () => {
    const s = await open({ cancel: (stop) => { stops.push(stop); return new Promise(() => {}); } });
    void s.cancel();
    await tick();
    s.stop();
    await open();
    await tick(10_000);
    expect(stops).toHaveLength(2);
    expect(stops[1]).toEqual({ ...stops[0], turn: "T" });
  });

  it("after the reload another turn runs: nothing is sent, and it is forgotten", async () => {
    (await press()).stop();
    const before = stops.length;
    server.write("t", turn("ended"));
    server.write("t2", turn("running"), { turn: "T2" });
    server.reachable = true;
    const again = await open();
    await tick(10_000);
    expect(again.getSnapshot().stopHeld).toBeNull();
    expect(stops).toHaveLength(before);
    expect(createOutbox("c1", window.localStorage, "").heldStop()).toBeNull();
  });

  it("goes with signing out", async () => {
    await press();
    forgetUnsent(window.localStorage);
    expect(createOutbox("c1", window.localStorage, "").heldStop()).toBeNull();
  });

  it("goes out after more than half a minute, and the words come back although only the stop had not got through", async () => {
    let through = false;
    const gone = () => { if (!through) throw new Unreachable(); };
    window.localStorage.setItem("chat.written..c1", JSON.stringify(["m1", "m2"]));
    const s = await open({
      cancel: async (stop) => { stops.push(stop); gone(); return { withdrawn: [{ messageId: "m1", text: "m1 in full" }], kept: ["m2"] }; },
      retract: async () => { gone(); throw new Refused(409, "unsupported"); },
    });
    queue("m1", "m2");
    await tick();
    await s.cancel();
    await tick(60_000);
    // The stream never broke, so nothing else would ask for them once more.
    expect(s.getSnapshot().outbox.map((i) => i.phase)).toEqual(["unreturned", "unreturned"]);
    through = true;
    await tick(10_000);
    expect(s.getSnapshot().outbox.map((i) => [i.messageId, i.text, i.phase, i.to])).toEqual([["m1", "m1 in full", "returned", "field"]]);
    expect([...s.getSnapshot().kept]).toEqual(["m2"]);
  });
});

it.each([["full", "setItem"], ["forbidden", "getItem"]])("a storage that is %s: what this tab wrote is still its own", async (_, broken) => {
  const no = () => { throw new Error("no storage"); };
  const s = await open({ send: async () => ({ delivery: null, duplicate: false }) }, { ...window.localStorage, length: 0, key: () => null, removeItem: () => {}, getItem: broken === "getItem" ? no : () => null, setItem: no } as Storage);
  s.send("mine");
  await tick();
  queue("id1");
  await tick();
  await s.cancel();
  expect(stops[0].own).toEqual(["id1"]);
});

it.each(["nothing new", "all of it has to be loaded anew"])("a request under way when the tab goes to rest starts nothing again: %s", async (what) => {
  let answerIt: (() => void) | null = null;
  const works = server.transport();
  let streams = 0;
  const changes = vi.fn((rev: number) => new Promise<Awaited<ReturnType<Transport["changes"]>>>((yes, no) => { answerIt = () => void works.changes(rev).then(yes, no); }));
  const s = await open({ changes, stream: (after, handlers) => {
    streams++;
    return works.stream(after, { ...handlers, onFrame: (f) => f.type !== "caught_up" && handlers.onFrame(f) });
  } });
  server.write("t", turn("ended"));
  await tick(100);
  s.seen(false);
  while (!answerIt) await tick(500);
  const [asked, opened] = [changes.mock.calls.length, streams];
  await tick(HIDDEN_MS + 1_000);
  if (what !== "nothing new") server.resetRev = server.nextRev++;
  (answerIt as () => void)();
  await tick(180_000);
  expect([changes.mock.calls.length, streams]).toEqual([asked, opened]);
  s.seen(true);
  await tick(1_000);
  (answerIt as () => void)();
  await tick(1_000);
  expect(streams).toBeGreaterThan(opened);
});
