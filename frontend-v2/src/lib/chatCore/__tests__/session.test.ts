import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearToken, signOut } from "@/lib/api";
import { ChatSession, LOST_GRACE_MS, UNCONFIRMED_AFTER_MS, UNDO_MS } from "../session";
import { placeAfter } from "../timeline";
import { Refused, Unreachable, type OutgoingMessage, type Transport } from "../transport";
import { FakeServer, answer, command, said, state, thought, turn } from "./fakeServer";

let server: FakeServer;
let sent: OutgoingMessage[];
let ids: number;
let net: boolean;
let storage: Storage;
const sessions: ChatSession[] = [];
let reloading = false;

beforeEach(() => {
  vi.useFakeTimers();
  server = new FakeServer();
  sent = [];
  ids = 0;
  net = true;
  window.localStorage.clear();
  storage = window.localStorage;
});
afterEach(() => {
  for (const s of sessions.splice(0)) s.stop();
  vi.useRealTimers();
});

const tick = (ms = 20) => vi.advanceTimersByTimeAsync(ms);

/** Takes each id once, like the real one (ADR-117 §5.2). */
const accepting = async (m: OutgoingMessage) => {
  if (!server.reachable) throw new Unreachable();
  sent.push(m);
  const known = [...server.entries.values()].some((e) => (e.event as { message?: string }).message === m.messageId);
  if (!known) server.write(`msg:${m.messageId}`, said(m.text, m.messageId));
  return { delivery: null, duplicate: known };
};

async function open(over: Partial<Transport> = {}): Promise<ChatSession> {
  const s = new ChatSession("c1", server.transport({ send: accepting, message: async (id) => {
    if (!server.reachable) throw new Unreachable();
    return server.entries.has(`msg:${id}`) ? { delivery: null } : null;
  }, ...over }), { storage, online: () => net, newId: () => `id${++ids}` });
  sessions.push(s);
  s.start();
  await tick();
  return s;
}
const phases = (s: ChatSession) => s.getSnapshot().outbox.map((i) => [i.text, i.phase, i.reason]);
const texts = (s: ChatSession) => s.getSnapshot().timeline.items.flatMap((i) => (i.type === "message" ? [i.text] : []));
const cut = async (ms: number, meanwhile?: () => void) => {
  server.reachable = false;
  server.cut();
  meanwhile?.();
  await tick(ms);
  server.reachable = true;
  await tick(20_000);
};

describe("connection", () => {
  it("says nothing about a short interruption", async () => {
    const s = await open();
    server.reachable = false;
    server.cut();
    await tick(500);
    server.reachable = true;
    await tick(1_000);
    expect(s.getSnapshot().link).toEqual({ kind: "ok" });
  });

  it("says 'nothing missed' only when caught up, with the right number and place", async () => {
    server.write("m", said("go", "x"));
    server.write("t", turn("running"), { turn: "T" });
    server.write("s1", command("a", "running"), { turn: "T" });
    let release = () => {};
    const real = server.transport();
    let hold = false;
    const s = await open({ stream: (after, h) => real.stream(after, { ...h, onFrame: (f) => {
      if (f.type === "caught_up" && hold) release = () => h.onFrame(f);
      else h.onFrame(f);
    } }) });
    server.reachable = false;
    server.cut();
    await tick(LOST_GRACE_MS + 10);
    expect(s.getSnapshot().link).toMatchObject({ kind: "lost" });
    server.write("s1", command("a", "done"));
    server.write("s2", thought("hm"), { turn: "T" });
    server.write("s3", command("b", "done"), { turn: "T" });
    server.write("t", turn("ended"));
    hold = true;
    server.reachable = true;
    await tick(20_000);
    expect(s.getSnapshot().link).toMatchObject({ kind: "lost" }); // everything is here, but the server has not said so
    release();
    // the changed step and the turn are no new entries
    expect(s.getSnapshot()).toMatchObject({ link: { kind: "back", reloaded: false }, away: { count: 2, firstKey: "s2" } });
    s.dismissLink();
    expect(s.getSnapshot()).toMatchObject({ link: { kind: "ok" }, away: null });
  });

  it("back in the foreground: a stream that died unnoticed is opened again, a living one is left alone", async () => {
    const opened = vi.fn();
    const real = server.transport();
    const s = await open({ stream: (after, h) => {
      opened();
      return real.stream(after, h);
    } });
    s.wake();
    await tick();
    expect(opened).toHaveBeenCalledTimes(1);
    server.open.clear(); // dead, and nobody told the browser
    server.write("a", thought("missed"));
    await tick(18_000);
    s.wake();
    await tick();
    expect(opened).toHaveBeenCalledTimes(2);
    expect(s.getSnapshot().store.entries.has("a")).toBe(true);
  });

  it("no divider when nothing came, and no claim about a chat that was loaded again", async () => {
    server.write("a", thought("1"));
    server.write("b", thought("2"));
    const s = await open();
    await cut(5_000);
    expect(s.getSnapshot()).toMatchObject({ link: { kind: "back", reloaded: false }, away: null });
    await cut(5_000, () => {
      server.remove("a");
      server.write("c", thought("3"));
    });
    expect(s.getSnapshot()).toMatchObject({ link: { kind: "back", reloaded: true }, away: null });
    expect([...s.getSnapshot().store.entries.keys()]).toEqual(["b", "c"]);
  });

  it("loads the chat by itself once the server answers", async () => {
    server.write("a", thought("1"));
    server.reachable = false;
    const s = await open();
    expect(s.getSnapshot().loadFailed).toBe("no_connection");
    server.reachable = true;
    await tick(2_000);
    expect(s.getSnapshot()).toMatchObject({ loadFailed: null, store: { loaded: true } });
  });

  it("a chat deleted while the connection was gone is gone, not 'no connection'", async () => {
    server.write("a", thought("1"));
    const s = await open();
    await cut(5_000, () => (server.deleted = true));
    expect(s.getSnapshot().store.gone).toBe(true);
    const before = s.getSnapshot();
    await tick(60_000);
    s.wake();
    await tick(1_000);
    expect(s.getSnapshot()).toBe(before);
  });

  it("a reload that breaks off keeps the old picture and loads again, never streams from a rev it does not hold", async () => {
    server.write("a", thought("1"));
    server.write("b", thought("2"));
    const from: number[] = [];
    const real = server.transport();
    let breaks = 1;
    const s = await open({
      newest: async () => {
        if (reloading && breaks-- > 0) throw new Unreachable();
        return real.newest();
      },
      stream: (after, h) => {
        from.push(after);
        return real.stream(after, h);
      },
    });
    reloading = true;
    server.remove("a");
    await tick();
    expect([...s.getSnapshot().store.entries.keys()]).toEqual(["a", "b"]);
    await tick(5_000);
    expect([...s.getSnapshot().store.entries.keys()]).toEqual(["b"]);
    expect(from).toEqual([2, 3]);
    reloading = false;
  });

  it("completes a turn that began before the newest page", async () => {
    server.write("t", turn("running"), { turn: "T" });
    for (let i = 0; i < 9; i++) server.write(`s${i}`, command(`${i}`, "done"), { turn: "T" });
    server.pageSize = 3;
    const s = await open();
    expect(s.getSnapshot().timeline.work).toBe("T");
  });
});

it("a missing part is said until it is read, and not where a gap entry says it itself", async () => {
  server.state = { ...state(1), record: { complete: false } };
  const s = await open();
  expect(s.getSnapshot()).toMatchObject({ toldIncomplete: false, timeline: { incomplete: true } });
  s.dismissIncomplete();
  expect((await open()).getSnapshot().toldIncomplete).toBe(true);
  server.write("gap:1", { kind: "gap", reason: "not_written", lost: null });
  await tick();
  expect(s.getSnapshot().timeline).toMatchObject({ incomplete: false, items: [{ type: "note", note: { kind: "gap" } }] });
});

it("a burst of frames is one picture, not one per frame", async () => {
  const s = await open();
  const pictures = vi.fn();
  s.subscribe(pictures);
  for (let i = 0; i < 300; i++) server.write(`e${i}`, thought(`${i}`));
  await tick(20);
  expect(s.getSnapshot().store.entries.size).toBe(300);
  expect(pictures).toHaveBeenCalledTimes(1);
});

describe("sending", () => {
  it("shows the message at once and hands over to the server's entry by id, not by text", async () => {
    const s = await open({ send: async (m) => {
      await new Promise((r) => setTimeout(r, 100));
      return accepting(m);
    } });
    s.send("same words");
    s.send("same words");
    expect(phases(s)).toEqual([["same words", "sending", undefined], ["same words", "sending", undefined]]);
    server.write("msg:id2", said("other text on the server", "id2"));
    await tick(20);
    expect(s.getSnapshot().outbox.map((i) => i.messageId)).toEqual(["id1"]);
    await tick(200);
    expect(s.getSnapshot().outbox).toEqual([]);
    expect(texts(s)).toHaveLength(2);
  });

  it("offline: never leaves the device, is not sent by itself, one tap sends it once", async () => {
    const s = await open();
    net = false;
    s.send("hello");
    await tick();
    expect(phases(s)).toEqual([["hello", "failed", "no_connection"]]);
    net = true;
    s.wake();
    await tick(60_000);
    expect(sent).toEqual([]);
    s.retryLocal("id1");
    s.retryLocal("id1");
    await tick();
    expect(sent.map((m) => m.messageId)).toEqual(["id1"]);
    expect(texts(s)).toEqual(["hello"]);
    expect(s.getSnapshot().outbox).toEqual([]);
  });

  it("the answer got lost: asks for the id, never says 'not sent', never makes a second one", async () => {
    let dropAnswer = true;
    const s = await open({ send: async (m) => {
      const r = await accepting(m);
      if (dropAnswer) throw new Unreachable();
      return r;
    } });
    s.send("once");
    const seen = new Set<string>();
    s.subscribe(() => s.getSnapshot().outbox.forEach((i) => seen.add(i.phase)));
    await tick(100);
    dropAnswer = false;
    expect(seen.has("failed")).toBe(false);
    expect(texts(s)).toEqual(["once"]);
  });

  it("accepted with nothing more known (`delivery: null`): no error, not delivered, asked about later", async () => {
    // The first message into a chat that is just opening.
    const asked = vi.fn(async (): Promise<{ delivery: null } | null> => ({ delivery: null }));
    const s = await open({ send: async () => ({ delivery: null, duplicate: false }), message: asked });
    s.send("first words");
    await tick();
    expect(phases(s)).toEqual([["first words", "accepted", undefined]]);
    await cut(70_000);
    expect(asked).toHaveBeenCalled();
    expect(phases(s)).toEqual([["first words", "accepted", undefined]]); // still kept: nobody has shown it
    server.write("msg:id1", said("first words", "id1"));
    await tick();
    expect(phases(s)).toEqual([]);
  });

  it("no answer at all: sending, then not confirmed; discarding has to wait; cleared up on return", async () => {
    const s = await open();
    server.reachable = false;
    server.cut();
    s.send("hm");
    await tick(1_000);
    expect(phases(s)[0][1]).toBe("sending");
    await tick(UNCONFIRMED_AFTER_MS);
    expect(phases(s)[0][1]).toBe("unconfirmed");
    s.discard("id1");
    expect(phases(s)).toHaveLength(1);
    server.reachable = true;
    await tick(20_000);
    expect(phases(s)).toEqual([["hm", "failed", "no_connection"]]);
    expect(sent).toEqual([]);
  });

  it("refused: keeps the reason of the server", async () => {
    const s = await open({ send: async () => {
      throw new Refused(422, "too_long");
    } });
    s.send("x");
    await tick();
    expect(phases(s)).toEqual([["x", "failed", "too_long"]]);
    expect(s.takeForEdit("id1")?.text).toBe("x");
    expect(s.getSnapshot().outbox).toEqual([]);
  });

  it("survives closing the app: failed stays failed, 'sending' is asked about", async () => {
    let s = await open({ send: () => new Promise(() => {}) });
    s.send("under way");
    net = false;
    s.send("failed one", [{ id: "f", name: "a.png" }]);
    await tick();
    s.stop();
    net = true;
    server.write("msg:id1", said("under way", "id1"));
    s = await open();
    expect(phases(s)).toEqual([["failed one", "failed", "no_connection"]]);
    expect(s.getSnapshot().outbox[0].attachments).toEqual([{ id: "f", name: "a.png" }]);
    s.saveDraft("half a thou");
    expect((await open()).draft()).toBe("half a thou");
  });

  it("belongs to the person signed in, and signing out leaves nothing on the device", async () => {
    const who = (userId: string) => new ChatSession("c1", server.transport(), { storage, online: () => false, userId, newId: () => `id-${userId}` });
    const [a, b] = [who("a"), who("b")];
    a.send("secret");
    a.saveDraft("half");
    await tick();
    expect([who("a").getSnapshot().outbox.length, who("a").draft()]).toEqual([1, "half"]);
    expect([who("b").getSnapshot().outbox.length, b.draft()]).toEqual([0, ""]);
    storage.setItem("mc_auth_token", "t");
    storage.setItem("mc_theme", "dark");
    clearToken(); // a session that ran out keeps them
    expect(who("a").draft()).toBe("half");
    signOut();
    expect(Object.keys(storage)).toEqual(["mc_theme"]);
  });

  it("discard can be undone for a few seconds", async () => {
    const s = await open();
    net = false;
    s.send("oops");
    await tick();
    s.discard("id1");
    expect(phases(s)).toEqual([]);
    s.undoDiscard();
    expect(phases(s)).toEqual([["oops", "failed", "no_connection"]]);
    s.discard("id1");
    await tick(UNDO_MS + 1);
    s.undoDiscard();
    expect(phases(s)).toEqual([]);
  });

  it("a failed message keeps its place and moves to where the agent got it", async () => {
    server.write("a0", thought("before"));
    const s = await open();
    net = false;
    s.send("first");
    await tick();
    net = true;
    s.send("second");
    await tick();
    const order = () => placeAfter(s.getSnapshot().timeline.items, s.getSnapshot().outbox).map((i) => ("text" in i ? i.text : "·"));
    expect(order()).toEqual(["·", "first", "second"]);
    s.retryLocal("id1");
    await tick();
    expect(order()).toEqual(["·", "second", "first"]);
  });

  it("tries a message of the server again under its id, once at a time", async () => {
    server.state = state(1, { queue: [{ messageId: "id9", state: "lost", text: "do it" }] });
    const s = await open({ send: async (m) => {
      sent.push(m);
      return { delivery: null, duplicate: true };
    } });
    const item = s.getSnapshot().timeline.items[0];
    if (item.type !== "message") throw new Error();
    void s.retrySent(item);
    void s.retrySent(item);
    expect([...s.getSnapshot().retrying]).toEqual(["id9"]);
    await tick();
    expect(sent.map((m) => m.messageId)).toEqual(["id9"]);
    expect(texts(s)).toEqual(["do it"]);
    expect(s.getSnapshot()).toMatchObject({ retrying: new Set(), notice: { code: "already_arrived" } });
  });
});

describe("stop", () => {
  beforeEach(() => {
    server.write("m", said("go", "x"));
    server.write("t", turn("running", { message: "x" }), { turn: "T" });
  });

  it("stays 'stopping' until the turn has ended, and asks once", async () => {
    const cancel = vi.fn(async () => {});
    const s = await open({ cancel });
    void s.cancel();
    await s.cancel();
    await tick();
    expect(cancel).toHaveBeenCalledTimes(1);
    expect(s.getSnapshot()).toMatchObject({ stopping: "T", timeline: { work: "T" } });
    server.write("t", turn("ended", { reason: "cancelled" }));
    await tick(20);
    expect(s.getSnapshot()).toMatchObject({ stopping: null, timeline: { work: null } });
  });

  it("takes waiting messages back before it stops", async () => {
    server.state = state(1, { working: "yes", queue: [{ messageId: "q", state: "queued", text: "later" }] });
    const calls: string[] = [];
    const s = await open({ cancel: async () => void calls.push("cancel"), retract: async (id) => void calls.push(`retract ${id}`) });
    expect((await s.cancel()).map((m) => m.text)).toEqual(["later"]);
    expect(calls).toEqual(["retract q", "cancel"]);
  });

  it("the answer is finished but a helper works on: there is something to stop, and it is not called stopped before it is", async () => {
    const cancel = vi.fn(async () => {});
    server.write("t", turn("ended"));
    server.state = state(1, { working: "yes", background: { running: 1, steps: [] } });
    const s = await open({ cancel });
    expect(s.getSnapshot().timeline).toMatchObject({ since: null, helpers: 1, work: "background" });
    await s.cancel();
    expect(cancel).toHaveBeenCalledTimes(1);
    server.say(state(2, { working: "yes", background: { running: 1, steps: [] } }));
    await tick();
    expect(s.getSnapshot().stopping).toBe("background");
    server.say(state(3, { working: "no", lastStop: { turn: null, outcome: "stopped" } }));
    await tick();
    expect(s.getSnapshot()).toMatchObject({ stopping: null, timeline: { work: null, stopUnconfirmed: false } });
    // the harness starts the model again by itself
    server.write("t2", turn("running", { trigger: "harness" }), { turn: "T2" });
    server.say(state(4, { working: "yes" }));
    await tick();
    expect(s.getSnapshot().timeline.work).toBe("T2");
  });

  it("a stop nobody could confirm ends the waiting and can be tried again", async () => {
    server.state = state(1, { working: "yes" });
    const s = await open();
    await s.cancel();
    server.write("t", turn("ended", { reason: "error", code: "stop_incomplete" }));
    server.say(state(2, { working: "unknown", canStop: "unknown", lastStop: { turn: "T", outcome: "incomplete" } }));
    await tick();
    expect(s.getSnapshot()).toMatchObject({ stopping: null, timeline: { work: "background", stopUnconfirmed: true } });
  });

  it("stopping once more: a second word that nobody could confirm it ends the waiting too", async () => {
    server.write("t", turn("ended", { reason: "error", code: "stop_incomplete" }));
    const unsure = (rev: number, at: string) => state(rev, { working: "unknown", canStop: "unknown", lastStop: { turn: "T", outcome: "incomplete", at } });
    server.state = unsure(1, "a");
    const cancel = vi.fn(async () => {});
    const s = await open({ cancel });
    await s.cancel();
    expect([cancel.mock.calls.length, s.getSnapshot().stopping]).toEqual([1, "background"]);
    server.say(unsure(2, "b"));
    await tick();
    expect(s.getSnapshot()).toMatchObject({ stopping: null, timeline: { stopUnconfirmed: true } });
  });

  it("a waiting message that is not there any more counts as taken back; one the agent has does not", async () => {
    const refuse = (reason: string) => async () => {
      throw new Refused(404, reason);
    };
    expect(await (await open({ retract: refuse("message_unknown") })).retract("q")).toBe(true);
    const s = await open({ retract: refuse("conflict") });
    expect([await s.retract("q"), s.getSnapshot().notice?.code]).toEqual([false, "already_arrived"]);
  });

  it("a turn that ends in the same moment is no error; a failed stop says so", async () => {
    const s = await open({ cancel: async () => {
      throw new Refused(409, "nothing_running");
    } });
    await s.cancel();
    expect(s.getSnapshot()).toMatchObject({ notice: null, stopping: null });
    const down = await open({ cancel: async () => {
      throw new Unreachable();
    } });
    await down.cancel();
    expect(down.getSnapshot()).toMatchObject({ notice: { code: "no_connection" }, stopping: null });
  });
});

it("two devices see the same chat, and the second answer to a question says so", async () => {
  const phone = await open();
  const desktop = await open({ answer: async () => {
    throw new Refused(409, "conflict");
  } });
  phone.send("from the phone");
  await tick();
  server.write("t", turn("ended", { messageId: "id1" }), { turn: "T" });
  server.write("a", answer("ok"), { turn: "T" });
  await tick(20);
  expect(desktop.getSnapshot().timeline).toEqual(phone.getSnapshot().timeline);
  expect(await desktop.answer("q", "accept")).toBe(false);
  expect(desktop.getSnapshot().notice?.code).toBe("already_answered");
});
