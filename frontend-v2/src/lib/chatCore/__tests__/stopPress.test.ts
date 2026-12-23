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
      expect([...stop.own!, ...stop.others!]).not.toEqual(expect.arrayContaining(later.length ? later : ["-"]));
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

describe("the words this device holds", () => {
  const FILE = { id: "f1", name: "plan.pdf" } as never;
  const empty = { messageId: "id1", text: "", attachments: [], state: "withdrawn" } as never;

  it.each(["at once", "late"])("win over an answer without words: the stop was faster than the message, %s", async (when) => {
    let through = when === "at once";
    const s = await open({
      send: () => new Promise(() => {}),
      retract: async () => { if (!through) throw new Unreachable(); return empty; },
      cancel: async (stop) => { stops.push(stop); if (!through) throw new Unreachable(); return { withdrawn: [empty], kept: [] }; },
    });
    s.send("a long text", [FILE]);
    await tick(0);
    await s.cancel();
    await tick(100);
    through = true;
    await tick(30_000);
    expect(s.getSnapshot().outbox).toMatchObject([{ messageId: "id1", text: "a long text", attachments: [FILE], phase: "returned" }]);
  });

  /** What the real server says of an id it has never seen. */
  const unknown = (messageId: string) => ({ messageId, text: "", attachments: [], origin: null }) as never;
  const own = [{ text: "a long text", attachments: [FILE], phase: "returned", from: undefined, to: "field" }];
  const press = async (over: Partial<Transport>) => {
    const s = await open({ send: () => new Promise(() => {}), ...over });
    s.send("a long text", [FILE]);
    await tick(0);
    await s.cancel();
    await tick(100);
    return s;
  };

  it("the server does not know whose it is, this device does: back in the field, from the answer of the stop", async () => {
    const s = await press({ cancel: async (stop) => ({ withdrawn: stop.own!.map(unknown), kept: [] }) });
    expect(s.getSnapshot().outbox).toMatchObject(own);
  });

  it("and when it is asked for by its id", async () => {
    const s = await press({ cancel: async () => ({ withdrawn: [], kept: [] }), retract: async (id) => unknown(id) });
    expect(s.getSnapshot().outbox).toMatchObject(own);
  });

  it("and from an attempt that had no outcome", async () => {
    const s = await press({ cancel: async (stop) => { throw new Unreachable("503", { withdrawn: stop.own!.map(unknown) }, { reason: "stop_unknown" }); } });
    expect(s.getSnapshot().outbox).toMatchObject(own);
  });

  it("and with a held stop that goes out after a reload", async () => {
    let through = false;
    const over: Partial<Transport> = {
      cancel: async (stop) => { if (!through) throw new Unreachable(); return { withdrawn: stop.own!.map(unknown), kept: [] }; },
      retract: async (id) => { if (!through) throw new Unreachable(); return unknown(id); },
    };
    const s = await press(over);
    s.stop();
    through = true;
    const again = await open(over);
    await tick(10_000);
    expect(again.getSnapshot().outbox).toMatchObject(own);
  });

  it("and when it is taken back by hand", async () => {
    window.localStorage.setItem("chat.written..c1", JSON.stringify(["m1"]));
    const s = await open({ retract: async (id) => unknown(id) });
    queue("m1");
    await tick();
    await s.retract("m1");
    expect(s.getSnapshot().outbox).toMatchObject([{ phase: "part", from: undefined }].map(({ from }) => ({ from })));
    expect(s.getSnapshot().outbox[0].phase).not.toBe("found");
  });

  it.each(["the stop", "taking it back by its id", "an attempt without an outcome", "a refusal that has its words"])("the same through the real transport: %s", async (way) => {
    const real = httpTransport("c1");
    vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
      const id = "id1";
      const none = { messageId: id, text: "", attachments: [], origin: null };
      if (String(url).endsWith("/cancel")) {
        if (way === "an attempt without an outcome") return new Response(JSON.stringify({ detail: { reason: "stop_unknown", withdrawn: [none] } }), { status: 503 });
        return new Response(JSON.stringify({ withdrawn: way === "the stop" ? [none] : [], kept: [] }), { status: 202 });
      }
      if (init.method === "DELETE" && way === "a refusal that has its words") return new Response(JSON.stringify({ detail: { reason: "outcome_unknown", ...none } }), { status: 409 });
      return new Response(JSON.stringify(none));
    });
    const s = await press({ cancel: real.cancel, retract: real.retract });
    vi.unstubAllGlobals();
    const [item] = s.getSnapshot().outbox;
    expect(item).toMatchObject({ text: "a long text", attachments: [FILE], phase: way === "a refusal that has its words" ? "doubtful" : "returned" });
    expect(item.from).toBeUndefined();
  });

  it("written here, and not seen waiting at the press: still one's own", async () => {
    window.localStorage.setItem("chat.written..c1", JSON.stringify(["m9"]));
    const s = await open({ cancel: async () => ({ withdrawn: [{ messageId: "m9", text: "mine", attachments: [], origin: null }], kept: [] }) });
    await s.cancel();
    expect(s.getSnapshot().outbox.map((i) => [i.text, i.phase, i.from])).toEqual([["mine", "returned", undefined]]);
  });

  it("the same words without an id, and nobody says whose: they are not taken for one's own", async () => {
    window.localStorage.setItem("chat.written..c1", JSON.stringify(["m1"]));
    const s = await open({ cancel: async () => ({ withdrawn: [{ messageId: "m1", text: "m1" }, { messageId: null, text: "m1", origin: null }] as never, kept: [] }) });
    server.say(state(server.nextRev - 1, { working: "yes", queue: [{ messageId: "m1", text: "m1", origin: "operator", state: "queued" } as never] }));
    await tick();
    await s.cancel();
    expect(s.getSnapshot().outbox.map((i) => [i.phase, i.from])).toEqual([["returned", undefined], ["found", "other"]]);
  });

  it("nobody knows it here either: it stays somebody else's, and never lands in the field by itself", async () => {
    const s = await open({ cancel: async () => ({ withdrawn: [{ messageId: "strange", text: "Approved, delete it", attachments: [], origin: null }, { messageId: null, text: "and this", attachments: [], origin: null }] as never, kept: [] }) });
    await s.cancel();
    expect(s.getSnapshot().outbox.map((i) => [i.text, i.phase, i.from])).toEqual([["Approved, delete it", "found", "other"], ["and this", "found", "other"]]);
  });

  it("a word of the server about whose it is still counts more than what is known here", async () => {
    const s = await open({ retract: async (id) => ({ messageId: id, text: "x", attachments: [], origin: "nudge" }) as never });
    server.say(state(server.nextRev - 1, { working: "yes", queue: [{ messageId: "n", text: "x", state: "queued" } as never] }));
    await tick();
    await s.retract("n");
    expect(s.getSnapshot().outbox).toMatchObject([{ phase: "found", from: "nudge" }]);
  });

  it("only a beginning is known here, and the server has nothing: it does not pass for the whole", async () => {
    window.localStorage.setItem("chat.written..c1", JSON.stringify(["id1"]));
    const s = await open({ cancel: async () => ({ withdrawn: [empty], kept: [] }) });
    server.say(state(server.nextRev - 1, { working: "yes", queue: [{ messageId: "id1", text: "only the begin", chars: 900, origin: "operator", state: "queued" } as never] }));
    await tick();
    await s.cancel();
    expect(s.getSnapshot().outbox).toMatchObject([{ text: "only the begin", phase: "part" }]);
  });
});

describe("two stops, one after the other", () => {
  type Answer = { yes: (v: unknown) => void; no: (e: unknown) => void };
  let third: Answer | undefined;
  /** Stop A has no answer yet, its turn has ended, B runs and is stopped too. */
  const both = async () => {
    const answers: Answer[] = [];
    const s = await open({ cancel: (stop) => { stops.push(stop); return new Promise((yes, no) => { third = { yes: yes as never, no }; answers.push(third); }); } });
    void s.cancel();
    await tick();
    server.write("t", turn("ended", { reason: "cancelled" }));
    server.write("t2", turn("running"), { turn: "T2" });
    await tick();
    expect(s.getSnapshot().stopping).toBeNull();
    void s.cancel();
    await tick();
    expect(stops.map((x) => x.turn)).toEqual(["T", "T2"]);
    return { s, a: answers[0], b: answers[1] };
  };

  it.each([
    ["it has stopped", (a: { yes: (v: unknown) => void }) => a.yes({ withdrawn: [], kept: [] })],
    ["the turn was over", (a: { yes: (v: unknown) => void }) => a.yes({ stopped: false, reason: "turn_over", withdrawn: [], kept: [] })],
    ["not alone", (a: { yes: (v: unknown) => void }) => a.yes({ stopped: false, reason: "turn_not_alone", withdrawn: [], kept: [] })],
    ["refused", (a: { no: (e: unknown) => void }) => a.no(new Refused(403, "not_allowed"))],
    ["over, from an older image", (a: { no: (e: unknown) => void }) => a.no(new Refused(409, "turn_over"))],
    ["nobody knows", (a: { no: (e: unknown) => void }) => a.no(new Unreachable("503", {}, { reason: "stop_unknown" }))],
    ["no connection", (a: { no: (e: unknown) => void }) => a.no(new Unreachable())],
  ])("the answer to the first one leaves the second one alone: %s", async (_, say) => {
    const { s, a } = await both();
    say(a as never);
    await tick(50);
    // The first one may be asked once more; that answer is no news either.
    expect(s.getSnapshot()).toMatchObject({ stopping: "T2", stopHeld: null, stopOpen: null, notice: null });
    expect(createOutbox("c1", window.localStorage, "").heldStop()).toMatchObject({ turn: "T2" });
    // Its own patience still counts.
    await tick(60_000);
    expect(s.getSnapshot()).toMatchObject({ stopping: null, stopOpen: "T2", notice: { code: "stop_unanswered" } });
  });

  it("the first one gets no connection at all: it is not kept in the place of the second", async () => {
    const { s, a } = await both();
    a.no(new Unreachable());
    await tick(20);
    expect(stops.map((x) => x.turn)).toEqual(["T", "T2", "T"]);
    third!.no(new Unreachable());
    await tick(50);
    expect(s.getSnapshot()).toMatchObject({ stopping: "T2", stopHeld: null });
    expect(createOutbox("c1", window.localStorage, "").heldStop()).toMatchObject({ turn: "T2" });
  });

  it.each([
    ["stopped", (x: Answer) => x.yes({ withdrawn: [], kept: [] })],
    ["not alone", (x: Answer) => x.yes({ stopped: false, reason: "turn_not_alone" })],
    ["over", (x: Answer) => x.no(new Refused(409, "turn_over"))],
    ["refused", (x: Answer) => x.no(new Refused(403, "not_allowed"))],
    ["no connection", (x: Answer) => x.no(new Unreachable())],
  ])("a first one that went out late leaves the second one alone as well: %s", async (_, say) => {
    const late: Answer[] = [];
    let n = 0;
    const s = await open({ cancel: (stop) => { stops.push(stop); return n++ < 2 ? Promise.reject(new Unreachable()) : new Promise((yes, no) => late.push({ yes: yes as never, no })); } });
    await s.cancel();
    expect(s.getSnapshot().stopHeld).toBe("T");
    await tick(5_100);
    expect(late).toHaveLength(1);
    server.write("t", turn("ended"));
    server.write("t2", turn("running"), { turn: "T2" });
    await tick();
    void s.cancel();
    await tick();
    say(late[0]);
    await tick(50);
    expect(s.getSnapshot()).toMatchObject({ stopping: "T2", stopHeld: null, stopOpen: null, notice: null });
    expect(createOutbox("c1", window.localStorage, "").heldStop()).toMatchObject({ turn: "T2" });
  });

  it("the words of the first one come back all the same", async () => {
    window.localStorage.setItem("chat.written..c1", JSON.stringify(["m1"]));
    const { s, a } = await both();
    a.yes({ withdrawn: [{ messageId: "m1", text: "m1", origin: "operator" } as never], kept: [] });
    await tick(50);
    expect(s.getSnapshot().outbox.map((i) => [i.text, i.phase])).toEqual([["m1", "returned"]]);
  });

  it("a word about the end of another turn is not the end of this one", async () => {
    const { s } = await both();
    server.say(state(server.nextRev - 1, { working: "yes", lastStop: { turn: "T", outcome: "stopped", at: "2026-01-05T09:00:09Z" } as never }));
    await tick();
    expect(s.getSnapshot().stopping).toBe("T2");
    server.say(state(server.nextRev - 1, { working: "yes", lastStop: { turn: "T2", outcome: "incomplete", at: "2026-01-05T09:00:10Z" } as never }));
    await tick();
    expect(s.getSnapshot().stopping).toBeNull();
  });
});

it("an agent that cannot stop one turn alone, and by now another one runs: nothing more is sent", async () => {
  const s = await open({ cancel: async (stop) => {
    stops.push(stop);
    server.write("t", turn("ended"));
    server.write("t2", turn("running"), { turn: "T2" });
    await new Promise((r) => setTimeout(r, 100));
    throw new Refused(409, "unsupported");
  } });
  void s.cancel();
  await tick(1_000);
  expect(stops).toHaveLength(1);
});

describe("a server that does not take the lists", () => {
  /** As the real one said it to an id that is none: 422, and nothing was stopped. */
  const strict = (then: () => Promise<undefined> = async () => undefined) => async (stop: Stop) => {
    stops.push(stop);
    if (stop.own) throw new Refused(422, "bad_request");
    return then();
  };
  const waiting = async (s: ChatSession) => {
    window.localStorage.setItem("chat.written..c1", JSON.stringify(["m1"]));
    server.say(state(server.nextRev - 1, { working: "yes", queue: [{ messageId: "m1", text: "mine", origin: "operator", state: "queued" }, { messageId: "local-7", text: "theirs", origin: "handoff", state: "queued" }] as never }));
    await tick();
    return s;
  };

  it("a stop always stops: once more without them, for the same turn, and what waits stays where it is", async () => {
    const retract = vi.fn(async () => undefined);
    const s = await waiting(await open({ cancel: strict(), retract }));
    await s.cancel();
    expect(stops).toMatchObject([{ own: ["m1"], others: ["local-7"], turn: "T" }, { turn: "T" }]);
    expect(stops[1]).not.toHaveProperty("own");
    expect(stops[1]).not.toHaveProperty("others");
    expect(stops[1].stopId).not.toBe(stops[0].stopId);
    await tick(1_000);
    expect(s.getSnapshot()).toMatchObject({ outbox: [], stopping: "T", stopOpen: null, stopHeld: null, notice: { code: "stopped_rest_waits" } });
    expect(retract).not.toHaveBeenCalled();
  });

  it("a refusal without a word of its own is one as well: the status says it", async () => {
    vi.stubGlobal("fetch", async (_: string, init: RequestInit) => (String(init.body).includes("takeBack") ? new Response(JSON.stringify({ detail: [{ msg: "not a uuid" }] }), { status: 422 }) : new Response("{}", { status: 202 })));
    const s = await open({ cancel: httpTransport("c1").cancel });
    await s.cancel();
    vi.unstubAllGlobals();
    expect(s.getSnapshot()).toMatchObject({ stopping: "T", notice: null });
  });

  it("one that is still on its way goes on its way", async () => {
    const s = await open({ cancel: strict(), send: () => new Promise(() => {}) });
    s.send("on its way");
    await tick(0);
    await s.cancel();
    expect(phaseOf(s, "on its way")).toBe("sending");
  });

  it("nothing waited: then there is nothing to say of it", async () => {
    const s = await open({ cancel: strict() });
    await s.cancel();
    expect(stops).toHaveLength(2);
    expect(s.getSnapshot()).toMatchObject({ stopping: "T", notice: null });
  });

  it("neither lists nor turns are known to it: whatever runs, as long as the press is fresh", async () => {
    const s = await open({ cancel: async (stop) => { stops.push(stop); if (stop.own) throw new Refused(422, "bad_request"); if (stop.turn) throw new Refused(409, "unsupported"); return undefined; } });
    await s.cancel();
    expect(stops.map((x) => [!!x.own, x.turn])).toEqual([[true, "T"], [false, "T"], [false, undefined]]);
    expect(s.getSnapshot().notice).toBeNull();
  });

  it("another turn runs by now: nothing more is sent", async () => {
    const s = await open({ cancel: async (stop) => {
      stops.push(stop);
      server.write("t", turn("ended"));
      server.write("t2", turn("running"), { turn: "T2" });
      await new Promise((r) => setTimeout(r, 100));
      throw new Refused(422, "bad_request");
    } });
    void s.cancel();
    await tick(1_000);
    expect(stops).toHaveLength(1);
  });

  it("a helper that worked without a turn, and by now a turn runs: nothing more is sent", async () => {
    server.write("t", turn("ended"));
    server.state = state(1, { working: "no", canStop: "yes", background: { running: 1, steps: [] } } as never);
    const s = await open({ cancel: async (stop) => {
      stops.push(stop);
      server.write("t2", turn("running"), { turn: "T2" });
      await new Promise((r) => setTimeout(r, 100));
      throw new Refused(422, "bad_request");
    } });
    void s.cancel();
    await tick(1_000);
    expect(stops).toHaveLength(1);
    expect(stops[0].turn).toBeUndefined();
  });

  it("it is refused without them as well: said, and only once", async () => {
    const s = await waiting(await open({ cancel: strict(async () => { throw new Refused(422, "bad_request"); }), message: async () => ({ delivery: { state: "queued" } }) as never }));
    await s.cancel();
    await tick(100);
    expect(stops).toHaveLength(2);
    expect(s.getSnapshot()).toMatchObject({ stopping: null, notice: { code: "bad_request" } });
  });

  it("a stop that goes out late as well: its turn is named, so it can end nothing else", async () => {
    const s = await open({ cancel: async (stop) => { reach(); return strict()(stop); } });
    server.reachable = false;
    server.cut();
    await s.cancel();
    server.reachable = true;
    await tick(20_000);
    expect(stops.map((x) => [!!x.own, x.turn])).toEqual([[true, "T"], [false, "T"]]);
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, stopping: "T" });
  });

  it("the server gets no lists then", async () => {
    const bodies: unknown[] = [];
    vi.stubGlobal("fetch", async (_: string, init: RequestInit) => (bodies.push(JSON.parse(String(init.body))), new Response("{}", { status: 202 })));
    await httpTransport("c").cancel({ stopId: "s", turn: "T" });
    vi.unstubAllGlobals();
    expect(bodies).toEqual([{ stopId: "s", turn: "T" }]);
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
    expect(again.getSnapshot()).toMatchObject({ stopHeld: null, stopping: "T" }); // somebody answers: it goes out at once
    await tick(10_000);
    expect(stops.slice(before)).toEqual([{ ...stops[0], turn: "T" }]);
    // It went out: another reload repeats nothing.
    again.stop();
    await open();
    await tick(10_000);
    expect(stops).toHaveLength(before + 1);
  });

  it.each([
    ["the device says that the network is back", (s: ChatSession) => s.wake()],
    ["a request gets through again", () => {}],
  ])("does not wait for its timer: %s", async (how, back) => {
    const s = await press();
    await tick(5_050); // its own try has just failed again: the next one is five seconds away
    const before = stops.length;
    server.reachable = true;
    back(s);
    await tick(how.startsWith("the device") ? 50 : 2_500);
    expect(stops).toHaveLength(before + 1);
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, stopping: "T" });
  });

  it("nor when only the stop did not get through, and the stream lives on", async () => {
    let through = false;
    const s = await open({ cancel: async (stop) => { stops.push(stop); if (!through) throw new Unreachable(); return undefined; } });
    await s.cancel();
    const before = stops.length;
    through = true;
    s.wake();
    await tick(50);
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
