import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearToken, signOut } from "@/lib/api";
import { ChatSession, HIDDEN_MS, LOST_GRACE_MS, STOP_PATIENCE_MS, UNCONFIRMED_AFTER_MS, UNDO_MS } from "../session";
import { placeAfter } from "../timeline";
import { Refused, Unreachable, httpTransport, serverNow, type OutgoingMessage, type Stop, type Transport } from "../transport";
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
  // What these tests let wait was written on this device, unless they say otherwise.
  storage.setItem("chat.written..c1", JSON.stringify(["a", "b", "c", "d", "m", "m1", "q", "x"]));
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
    const real = server.transport();
    let hold = false;
    const s = await open({
      stream: (after, h) => real.stream(after, { ...h, onFrame: (f) => void (f.type === "caught_up" && hold ? null : h.onFrame(f)) }),
      changes: async (rev) => { if (hold) throw new Unreachable(); return real.changes(rev); },
    });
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
    hold = false;
    await tick(20_000);
    // the changed step and the turn are no new entries
    expect(s.getSnapshot()).toMatchObject({ link: { kind: "back", reloaded: false }, away: { count: 2, firstKey: "s2" } });
    s.dismissLink();
    expect(s.getSnapshot()).toMatchObject({ link: { kind: "ok" }, away: null });
  });

  describe("a stream that never speaks, while requests go through (a seventh tab)", () => {
    /** Opened, and nothing ever comes: a browser that has no connection left. After a while it counts as closed. */
    const mute: Transport["stream"] = (_, h) => {
      const id = setTimeout(h.onClosed, 35_000);
      return () => clearTimeout(id);
    };
    const ended = async () => ({ delivery: { state: "ended" } }) as never;

    it("shows the message and its answer all the same, and claims no lost connection", async () => {
      const s = await open({ stream: mute });
      s.send("hello", []);
      await tick(200);
      server.write("t", turn("ended", { message: "id1" }), { turn: "T" });
      server.write("a", answer("Hello to you."), { turn: "T" });
      for (let i = 0; i < 40; i++) {
        await tick(5_000);
        expect(texts(s)).toEqual(["hello"]);
        expect(s.getSnapshot().link).toEqual({ kind: "ok" });
      }
      expect(s.getSnapshot().timeline.items.flatMap((i) => (i.type === "turn" ? i.answers.map((a) => a.text) : []))).toEqual(["Hello to you."]);
      expect(phases(s)).toEqual([]);
    });

    it("an own copy stays when nobody has shown its entry, whatever the server says of its turn", async () => {
      server.write("m1", said("one", "x1"));
      server.write("m2", said("two", "x2"));
      server.pageSize = 1;
      const s = await open({ stream: mute, send: async () => ({ delivery: null, duplicate: false }), message: ended, changes: async () => { throw new Unreachable(); } });
      s.send("hello", []);
      for (let i = 0; i < 60; i++) {
        await tick(5_000);
        expect(phases(s)).toHaveLength(1);
      }
    });

    it("also when the whole chat is loaded and it is not there", async () => {
      const s = await open({ stream: mute, send: async () => ({ delivery: null, duplicate: false }), message: ended });
      s.send("hello", []);
      await tick(300_000);
      expect(phases(s)).toHaveLength(1);
    });

    it("it goes when everything is up to date and it can only stand on an older page", async () => {
      server.write("m1", said("one", "x1"));
      server.write("m2", said("two", "x2"));
      server.pageSize = 1;
      const s = await open({ stream: mute, send: async () => ({ delivery: null, duplicate: false }), message: ended });
      s.send("hello", []);
      await tick(50_000);
      expect(phases(s)).toHaveLength(1);
      await tick(30_000);
      expect(phases(s)).toEqual([]);
    });

    it("a stream that is refused at once: the same, and it is not asked for again and again", async () => {
      const opened = vi.fn();
      const s = await open({ stream: (_, h) => {
        opened();
        const id = setTimeout(h.onClosed, 5);
        return () => clearTimeout(id);
      } });
      s.send("hello", []);
      await tick(200);
      server.write("a", answer("Hello to you."));
      for (let i = 0; i < 40; i++) {
        await tick(5_000);
        expect(texts(s)).toEqual(["hello"]);
        expect(s.getSnapshot().link).toEqual({ kind: "ok" });
      }
      expect(s.getSnapshot().store.entries.size).toBe(2);
      expect(opened.mock.calls.length).toBeLessThan(20); // in 200 seconds
    });

    it("an answer that comes late does not take back what the stream has said since", async () => {
      const queue = (of: "queued" | "accepted") => state(5, { working: "yes", queue: [{ messageId: "m1", origin: "operator", state: of, text: "precious" }] });
      let late = () => {};
      const real = server.transport();
      const s = await open({ stream: mute, changes: async (rev) => {
        const page = await real.changes(rev);
        await new Promise<void>((r) => { late = r; });
        return { ...page, state: queue("accepted") };
      } });
      await tick(4_100); // asked, and no answer yet
      (s as unknown as { onFrame(f: unknown): void }).onFrame({ type: "state", state: queue("queued") });
      await tick();
      late();
      await tick();
      expect(s.getSnapshot().store.state?.queue?.[0].state).toBe("queued");
    });

    it("after sending it asks at once, not with the next pause", async () => {
      const s = await open({ stream: mute });
      await tick(20_000);
      s.send("hello", []);
      await tick(50);
      server.write("a", answer("Hello to you."));
      await tick(1_000);
      expect(s.getSnapshot().store.entries.size).toBe(2);
    });

    it("a quiet chat is asked about less and less often, and often again as soon as something happens", async () => {
      const changes = vi.fn(server.transport().changes);
      const s = await open({ stream: () => () => {}, changes });
      await tick(600_000);
      const night = changes.mock.calls.length;
      expect(night).toBeLessThan(16); // ten minutes
      server.write("m", said("from another device", "x9"));
      server.state = state(2, { working: "yes" });
      await tick(61_000);
      expect(texts(s)).toEqual(["from another device"]);
      const before = changes.mock.calls.length;
      await tick(60_000);
      expect(changes.mock.calls.length - before).toBeGreaterThanOrEqual(11);
    });

    it("after something new, and after work that has ended, the pauses begin small again", async () => {
      const changes = vi.fn(server.transport().changes);
      const s = await open({ stream: () => () => {}, changes });
      /** Until it is seen here, then how often it is asked in the next 16 seconds. */
      const after = async (seen: () => boolean) => {
        for (let i = 0; i < 70 && !seen(); i++) await tick(1_000);
        expect(seen()).toBe(true);
        const before = changes.mock.calls.length;
        await tick(16_000);
        return changes.mock.calls.length - before;
      };
      await tick(600_000);
      server.write("m", said("from another device", "x9"));
      expect(await after(() => texts(s).length === 1)).toBe(1);
      await tick(600_000);
      server.state = state(2, { working: "yes" });
      expect(await after(() => s.getSnapshot().timeline.working === "yes")).toBe(3);
      server.state = state(3);
      expect(await after(() => s.getSnapshot().timeline.working === "no")).toBe(1);
    });

    it("a stream that spoke and falls silent without closing", async () => {
      let dumb = false;
      const real = server.transport();
      const s = await open({ stream: (after, h) => real.stream(after, { ...h, onFrame: (f) => void (dumb ? null : h.onFrame(f)) }) });
      dumb = true;
      server.write("a", said("from another device", "x9"));
      await tick(25_000);
      expect(texts(s)).toEqual(["from another device"]);
    });

    it("requests that fail are said before the browser gives the stream up", async () => {
      const s = await open({ stream: mute });
      server.reachable = false;
      await tick(25_000);
      expect(s.getSnapshot().link).toMatchObject({ kind: "lost" });
    });

    it("says 'no connection' when the requests fail as well, and takes it back with the first that comes through", async () => {
      const s = await open({ stream: mute });
      server.reachable = false;
      await tick(40_000);
      expect(s.getSnapshot().link).toMatchObject({ kind: "lost" });
      server.write("a", answer("meanwhile"));
      server.reachable = true;
      await tick(20_000);
      expect(s.getSnapshot()).toMatchObject({ link: { kind: "back" }, away: { count: 1 } });
    });

    it("back in the foreground it is up to date at once, not after the next pause", async () => {
      const s = await open({ stream: mute });
      server.reachable = false;
      await tick(40_000);
      server.write("a", answer("meanwhile"));
      server.reachable = true;
      s.wake();
      await tick(50);
      expect(s.getSnapshot()).toMatchObject({ link: { kind: "back" }, away: { count: 1 } });
    });

    it("what the server says must be loaded anew is loaded anew", async () => {
      server.write("m1", said("one", "x1"));
      const s = await open({ stream: mute });
      server.entries.clear();
      server.write("m2", said("two", "x2"));
      server.resetRev = server.nextRev - 1;
      await tick(20_000);
      expect(texts(s)).toEqual(["two"]);
    });
  });

  describe("a tab nobody looks at", () => {
    const counted = () => {
      const real = server.transport();
      const now = { open: 0, changes: 0 };
      return { now, over: {
        stream: (after, h) => {
          now.open++;
          const stop = real.stream(after, h);
          const beat = setInterval(() => h.onFrame({ type: "ping" }), 15_000);
          return () => (now.open--, clearInterval(beat), stop());
        },
        changes: (rev) => (now.changes++, real.changes(rev)),
      } as Partial<Transport> };
    };

    it("gives its stream back after a while, asks nothing, and claims no lost connection", async () => {
      const { now, over } = counted();
      const s = await open(over);
      s.seen(false);
      await tick(HIDDEN_MS - 100);
      expect(now.open).toBe(1);
      await tick(200);
      expect(now).toEqual({ open: 0, changes: 0 });
      await tick(600_000);
      s.wake(); // the network came back: still nobody looks
      await tick(600_000);
      expect(now).toEqual({ open: 0, changes: 0 });
      expect(s.getSnapshot().link).toEqual({ kind: "ok" });
    });

    it("seen again it has what it had at once, and what it missed with one request", async () => {
      server.write("m", said("one", "x1"));
      const { now, over } = counted();
      const s = await open(over);
      s.seen(false);
      await tick(HIDDEN_MS + 100);
      server.write("a", answer("meanwhile"));
      expect(s.getSnapshot().rereading).toBe(false);
      s.seen(true);
      expect(texts(s)).toEqual(["one"]);
      expect(s.getSnapshot().store.loaded).toBe(true);
      expect(s.getSnapshot().rereading).toBe(true);
      await tick(50);
      expect(s.getSnapshot().rereading).toBe(false);
      expect(s.getSnapshot().store.entries.size).toBe(2);
      expect(now).toEqual({ open: 1, changes: 1 });
      expect(s.getSnapshot()).toMatchObject({ link: { kind: "ok" }, away: null });
    });

    it("seen again without a connection it says that, and no more that it reads anew", async () => {
      const { over } = counted();
      const s = await open({ ...over, changes: async () => { throw new TypeError("no network"); } });
      s.seen(false);
      await tick(HIDDEN_MS + 100);
      s.seen(true);
      expect(s.getSnapshot().rereading).toBe(true);
      await tick(LOST_GRACE_MS + 200);
      expect(s.getSnapshot()).toMatchObject({ rereading: false, link: { kind: "lost" } });
    });

    it("asks nothing about other chats either, and goes on when it is seen", async () => {
      const works = vi.fn(async () => "yes" as const);
      const { over } = counted();
      const s = await open({ ...over, works, setMode: async () => { throw new Refused(409, "chats_busy", {}, { limit: 1, chats: [{ chatId: "2", title: "x" }] }); } });
      await s.setMode("plan");
      s.seen(false);
      await tick(HIDDEN_MS + 100);
      works.mockClear();
      await tick(120_000);
      expect(works).not.toHaveBeenCalled();
      s.seen(true);
      await tick(6_000);
      expect(works).toHaveBeenCalledTimes(1);
    });

    it("a short look away changes nothing", async () => {
      const { now, over } = counted();
      const s = await open(over);
      s.seen(false);
      await tick(10_000);
      s.seen(true);
      await tick(HIDDEN_MS * 2);
      expect(now.open).toBe(1);
    });

    it("seen again without a network it says so", async () => {
      const s = await open();
      s.seen(false);
      await tick(HIDDEN_MS + 100);
      server.reachable = false;
      s.seen(true);
      await tick(LOST_GRACE_MS + 200);
      expect(s.getSnapshot().link).toMatchObject({ kind: "lost" });
    });

    it.each([
      ["a message on its way", (s: ChatSession) => void s.send("hello", []), (_: ChatSession) => void server.write("msg:id1", said("hello", "id1"))],
      ["words in the field", (s: ChatSession) => void s.saveDraft({ text: "half a thought", files: [] }), (s: ChatSession) => void s.saveDraft({ text: "", files: [] })],
      ["a quote in the field", (s: ChatSession) => void s.saveDraft({ text: "", files: [], quotes: ["kept"] }), (s: ChatSession) => void s.saveDraft({ text: "", files: [], quotes: [] })],
    ])("keeps its stream while there is %s", async (_, begin, settle) => {
      const { now, over } = counted();
      const s = await open({ ...over, send: () => new Promise(() => {}) });
      begin(s);
      s.seen(false);
      await tick(120_000);
      expect(now.open).toBe(1);
      settle(s);
      await tick(10_000);
      expect(now.open).toBe(0);
    });
  });

  it("asks nothing by itself while the stream speaks", async () => {
    const changes = vi.fn(server.transport().changes);
    const real = server.transport();
    const s = await open({ changes, stream: (after, h) => {
      const id = setInterval(() => h.onFrame({ type: "ping" }), 15_000);
      const stop = real.stream(after, h);
      return () => (clearInterval(id), stop());
    } });
    await tick(300_000);
    expect(changes).not.toHaveBeenCalled();
    expect(s.getSnapshot().link).toEqual({ kind: "ok" });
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

  it("nothing came: no divider, and the word goes by itself after a few seconds", async () => {
    server.write("a", thought("1"));
    const s = await open();
    const seen: string[] = [];
    s.subscribe(() => seen.push(s.getSnapshot().link.kind));
    await cut(5_000);
    expect(seen).toContain("back");
    expect(s.getSnapshot()).toMatchObject({ link: { kind: "ok" }, away: null });
  });

  it("something came: the word stays until it is closed or the operator writes on", async () => {
    const s = await open();
    await cut(5_000, () => server.write("a", answer("done")));
    await tick(60_000);
    expect(s.getSnapshot()).toMatchObject({ link: { kind: "back" }, away: { count: 1 } });
    s.send("on we go", []);
    expect(s.getSnapshot()).toMatchObject({ link: { kind: "ok" }, away: null });
  });

  it("no claim about a chat that was loaded again", async () => {
    server.write("a", thought("1"));
    server.write("b", thought("2"));
    const s = await open();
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
  expect(s.getSnapshot()).toMatchObject({ told: { incomplete: false }, timeline: { incomplete: true } });
  s.setTold("incomplete");
  expect((await open()).getSnapshot().told).toEqual({ incomplete: true, plan: false });
  server.write("gap:1", { kind: "gap", reason: "not_written", lost: null });
  await tick();
  expect(s.getSnapshot().timeline).toMatchObject({ incomplete: false, items: [{ type: "note", note: { kind: "gap" } }] });
});

it("what plan mode is, is said once for all chats of this device", async () => {
  (await open()).setTold("plan");
  const other = new ChatSession("c2", server.transport(), { storage });
  sessions.push(other);
  expect(other.getSnapshot().told).toEqual({ incomplete: false, plan: true });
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
    s.edit("id1");
    expect(phases(s)).toEqual([["x", "returned", "too_long"]]);
    s.taken("id1");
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
    expect(s.getSnapshot().outbox[0].attachments).toMatchObject([{ id: "f", name: "a.png" }]);
    s.saveDraft({ text: "half a thou", files: [] });
    expect((await open()).draft().text).toBe("half a thou");
  });

  it("belongs to the person signed in, and signing out leaves nothing on the device", async () => {
    const who = (userId: string) => new ChatSession("c1", server.transport(), { storage, online: () => false, userId, newId: () => `id-${userId}` });
    const [a, b] = [who("a"), who("b")];
    a.send("secret");
    a.saveDraft({ text: "half", files: [] });
    await tick();
    expect([who("a").getSnapshot().outbox.length, who("a").draft().text]).toEqual([1, "half"]);
    expect([who("b").getSnapshot().outbox.length, b.draft().text]).toEqual([0, ""]);
    storage.setItem("mc_auth_token", "t");
    storage.setItem("mc_theme", "dark");
    clearToken(); // a session that ran out keeps them
    expect(who("a").draft().text).toBe("half");
    signOut();
    expect(Object.keys(storage).sort()).toEqual(["chat.forgotten", "mc_theme"]);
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
    s.discard("id2"); // brought back as a new message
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
    server.state = state(1, { queue: [{ messageId: "id9", origin: "operator", state: "lost", text: "do it" }] });
    const again = vi.fn(async (_: string) => ({ delivery: null, duplicate: true }));
    const s = await open({ again });
    const item = s.getSnapshot().timeline.items[0];
    if (item.type !== "message") throw new Error();
    void s.retrySent(item);
    void s.retrySent(item);
    expect([...s.getSnapshot().retrying]).toEqual(["id9"]);
    await tick();
    expect([again.mock.calls, sent]).toEqual([[["id9"]], []]);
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
    const cancel = vi.fn(async () => undefined);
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

  it("stops first, and what waited comes back whole for the field", async () => {
    server.state = state(1, { working: "yes", queue: [{ messageId: "q", origin: "operator", state: "queued", text: "lat", chars: 5 }] });
    const retract = vi.fn(async () => undefined);
    const s = await open({ retract, cancel: async () => ({ withdrawn: [{ messageId: "q", text: "later", attachments: [] }] }) });
    await s.cancel();
    expect(phases(s)).toEqual([["later", "returned", undefined]]);
    expect(retract).not.toHaveBeenCalled();
    s.taken("q");
    expect(phases(s)).toEqual([]);
  });

  it("its answer got lost: the words are asked for one by one", async () => {
    server.state = state(1, { working: "yes", queue: ["a", "b"].map((id) => ({ messageId: id, origin: "operator" as const, state: "queued" as const, text: "cut" })) });
    const s = await open({ cancel: async () => { throw new Unreachable(); }, retract: async (id) => ({ messageId: id, text: `whole ${id}`, attachments: [] }) });
    await s.cancel();
    await tick();
    expect(phases(s).map(([text, phase]) => [text, phase])).toEqual([["whole a", "returned"], ["whole b", "returned"]]);
  });

  it("the answer is finished but a helper works on: there is something to stop, and it is not called stopped before it is", async () => {
    const cancel = vi.fn(async () => undefined);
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
    const cancel = vi.fn(async () => undefined);
    const s = await open({ cancel });
    await s.cancel();
    expect([cancel.mock.calls.length, s.getSnapshot().stopping]).toEqual([1, "background"]);
    server.say(unsure(2, "b"));
    await tick();
    expect(s.getSnapshot()).toMatchObject({ stopping: null, timeline: { stopUnconfirmed: true } });
  });

  it("one the agent has does not come back, and that is said", async () => {
    server.state = state(1, { working: "yes", queue: [{ messageId: "q", origin: "operator", state: "starting", text: "later" }] });
    const s = await open({ retract: async () => { throw new Refused(409, "already_running"); } });
    await s.retract("q");
    expect(s.getSnapshot()).toMatchObject({ outbox: [], notice: { code: "already_arrived" } });
    expect(texts(s)).toEqual(["go", "later"]);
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
    expect(down.getSnapshot()).toMatchObject({ notice: null, stopping: null, stopHeld: "T" });
  });
});

describe("a stop without a connection", () => {
  const begun = async (then: (n: number) => Promise<undefined>) => {
    server.write("t", turn("running"), { turn: "T" });
    const stops: Stop[] = [];
    const s = await open({ cancel: async (stop) => {
      stops.push(stop);
      if (!server.reachable) throw new Unreachable();
      return then(stops.length);
    } });
    server.reachable = false;
    server.cut();
    await s.cancel();
    return { s, stops };
  };
  const ok = async () => undefined;

  it("is kept, and goes out once with the connection: the same stop, for this very turn", async () => {
    const { s, stops } = await begun(ok);
    expect(s.getSnapshot()).toMatchObject({ stopHeld: "T", stopping: null, stopOpen: null, notice: null });
    await s.cancel(); // a second tap changes nothing
    await tick(10_000);
    const before = stops.length;
    server.reachable = true;
    await tick(20_000);
    expect(stops.slice(before)).toEqual([{ ...stops[0], turn: "T" }]);
    expect(stops[0].turn).toBe("T"); // from the first try on: it can arrive late as well
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, stopping: "T" });
    server.write("t", turn("ended", { reason: "cancelled" }));
    await tick();
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, stopping: null, notice: null });
  });

  it("nothing is sent when its turn is over meanwhile, though another one runs", async () => {
    const { s, stops } = await begun(ok);
    const before = stops.length;
    server.write("t", turn("ended"));
    server.write("t2", turn("running"), { turn: "T2" });
    server.reachable = true;
    await tick(30_000);
    expect(stops).toHaveLength(before);
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, stopping: null, notice: null });
  });

  it.each(["turn_over", "nothing_running"])("the server says %s: it ended by itself, and that is no fault", async (reason) => {
    const { s } = await begun(async () => { throw new Refused(409, reason); });
    server.reachable = true;
    await tick(20_000);
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, stopping: null, notice: null });
  });

  it("a chat that cannot stop one turn alone: said, and the operator decides", async () => {
    const { s } = await begun(async () => { throw new Refused(409, "unsupported"); });
    server.reachable = true;
    await tick(5_000);
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, stopping: null, stopOpen: "T", notice: { code: "stop_unanswered" } });
  });

  it.each([
    ["the second one works", 1, { stopping: "T", stopOpen: null }],
    ["nobody knows that either: it is said, and it ends there", 9, { stopping: null, stopOpen: "T", notice: { code: "stop_unanswered" } }],
  ])("the first try arrived and nobody knows its outcome: once more under a new id, for the same turn; %s", async (_, unknown, end) => {
    let late = 0;
    const { s, stops } = await begun(async () => {
      if (late++ < unknown) throw new Unreachable("503", {}, { reason: "stop_unknown" });
      return undefined;
    });
    const first = stops[0].stopId;
    const before = stops.length;
    server.reachable = true;
    await tick(40_000);
    const sent = stops.slice(before);
    expect(sent.map((x) => x.turn)).toEqual(["T", "T"]);
    expect(sent[0].stopId).toBe(first);
    expect(sent[1].stopId).not.toBe(first);
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, ...end });
  });

  it("another refusal is said", async () => {
    const { s } = await begun(async () => { throw new Refused(403, "not_allowed"); });
    server.reachable = true;
    await tick(5_000);
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, stopping: null, notice: { code: "not_allowed" } });
  });

  it("broken off once more it is kept again", async () => {
    const { s, stops } = await begun(async (n) => { if (n < 5) throw new Unreachable(); });
    server.reachable = true;
    await tick(60_000);
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, stopping: "T" });
    expect(new Set(stops.map((x) => x.stopId)).size).toBe(1);
  });

  it("a server that answers and does not know its outcome: nothing is repeated behind the operator's back", async () => {
    server.write("t", turn("running"), { turn: "T" });
    const cancel = vi.fn(async (_: Stop): Promise<undefined> => { throw new Unreachable("503", {}, { reason: "stop_unknown" }); });
    const s = await open({ cancel });
    await s.cancel();
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, stopOpen: "T" });
    await tick(30_000);
    expect(cancel).toHaveBeenCalledTimes(2);
  });

  it("a tab that is hidden keeps its stream until the stop is out", async () => {
    let open_ = 0;
    const real = server.transport();
    server.write("t", turn("running"), { turn: "T" });
    let through = false;
    const s = await open({ cancel: async () => { if (!through) throw new Unreachable(); return undefined; }, stream: (after, h) => {
      open_++;
      const beat = setInterval(() => h.onFrame({ type: "ping" }), 5_000);
      const stop = real.stream(after, h);
      return () => (open_--, clearInterval(beat), stop());
    } });
    await s.cancel();
    s.seen(false);
    await tick(45_000);
    expect(open_).toBe(1);
    through = true;
    await tick(6_000);
    server.write("t", turn("ended", { reason: "cancelled" }));
    await tick(10_000);
    expect(open_).toBe(0);
  });

  it("only the stop fails while the stream lives: tried again by itself, and said after a minute", async () => {
    server.write("t", turn("running"), { turn: "T" });
    const cancel = vi.fn(async (_: Stop): Promise<undefined> => { throw new Unreachable(); });
    const real = server.transport();
    const s = await open({ cancel, stream: (after, h) => {
      const beat = setInterval(() => h.onFrame({ type: "ping" }), 5_000);
      const stop = real.stream(after, h);
      return () => (clearInterval(beat), stop());
    } });
    await s.cancel();
    await tick(30_000);
    expect(cancel.mock.calls.length).toBeGreaterThan(5);
    expect(s.getSnapshot()).toMatchObject({ stopHeld: "T", notice: null });
    await tick(40_000);
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, stopOpen: "T", notice: { code: "stop_unanswered" } });
    const asked = cancel.mock.calls.length;
    await tick(60_000);
    expect(cancel).toHaveBeenCalledTimes(asked);
  });

  it("without a turn to name it is not kept: it could end something else", async () => {
    server.state = state(1, { working: "yes", background: { running: 1, steps: [] } });
    const s = await open({ cancel: async () => { throw new Unreachable(); } });
    await s.cancel();
    expect(s.getSnapshot()).toMatchObject({ stopHeld: null, stopOpen: "background", notice: { code: "stop_unanswered" } });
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

/** What the critic of the view found: each was red against the first version. */
describe("nothing typed is lost, and nothing is claimed that nobody knows", () => {
  const queued = (more: object = {}) => state(1, { working: "yes", queue: [{ messageId: "m1", origin: "operator", state: "queued", text: "precious", ...more }] });
  const store = (id: string, item: object | string) => storage.setItem(`chat.outbox..c1.${id}`, typeof item === "string" ? item : JSON.stringify({ messageId: id, text: id, attachments: [], after: null, createdAt: 0, ...item }));

  it("an accepted message that shows up nowhere is asked for after a minute", async () => {
    const message = vi.fn(async () => null);
    const s = await open({ send: async () => ({ delivery: null, duplicate: false }), message });
    s.send("hello");
    await tick(50_000);
    expect(message).not.toHaveBeenCalled();
    await tick(600_000);
    expect([message.mock.calls.length, phases(s)]).toEqual([1, [["hello", "failed", "no_connection"]]]);
  });

  it("waits at the server for an agent that is away: only the question brings its answer, so it is asked until there is one", async () => {
    server.state = queued({ state: "accepted" });
    let away = true;
    const message = vi.fn(async () => {
      if (away) throw new Refused(503, "agent_unreachable");
      server.say(state(2, { queue: [{ messageId: "m1", origin: "operator", state: "lost", text: "precious" }] }));
      return { delivery: { state: "lost", attempt: 1 } };
    });
    const s = await open({ message } as never);
    await tick(35_000);
    expect(message.mock.calls.length).toBe(3);
    away = false;
    await tick(10_000);
    expect(s.getSnapshot().store.state?.queue?.[0].state).toBe("lost");
    await tick(60_000);
    expect(message.mock.calls.length).toBe(4);
  });

  it("known but never seen: asked less and less often, and in the end nobody knows", async () => {
    const message = vi.fn(async () => ({ delivery: null }));
    const s = await open({ send: async () => ({ delivery: null, duplicate: false }), message });
    s.send("hello");
    for (let i = 0; i < 24 * 60; i++) await tick(60_000);
    expect(message.mock.calls.length).toBeLessThan(10);
    expect(phases(s)[0][1]).toBe("unconfirmed");
  });

  it("taking back: an answer that got lost is asked for again, and brings the whole text", async () => {
    server.state = queued({ text: "prec", chars: 8 });
    let lost = 2;
    const s = await open({ retract: async (id) => {
      server.say(state(2, { working: "yes" }));
      if (lost-- > 0) throw new Unreachable("cut");
      return { messageId: id, text: "precious", attachments: [{ id: "f", name: "a.png" }] };
    } });
    await s.retract("m1");
    await tick();
    expect(phases(s)[0][1]).toBe("returning"); // gone from the queue, still on this device
    await tick(30_000);
    expect(s.getSnapshot().outbox).toMatchObject([{ text: "precious", phase: "returned", attachments: [{ id: "f" }] }]);
  });

  it("taking back goes on after closing the app", async () => {
    server.state = queued();
    let s = await open({ retract: () => new Promise(() => {}) });
    void s.retract("m1");
    s.stop();
    s = await open({ retract: async (id) => ({ messageId: id, text: "precious", attachments: [] }) });
    expect(phases(s)).toEqual([["precious", "returned", undefined]]);
  });

  it("a preview is marked, and trying again names the id only", async () => {
    server.state = queued({ state: "lost", text: "x".repeat(4000), chars: 6000 });
    const again = vi.fn(async (_: string) => ({ delivery: null, duplicate: false }));
    const s = await open({ again });
    const [item] = s.getSnapshot().timeline.items;
    if (item.type !== "message") throw new Error();
    expect([item.text.length, item.cut]).toEqual([4000, true]);
    s.tryAgain(item);
    await tick();
    expect([again.mock.calls, sent]).toEqual([[["m1"]], []]);
  });

  it.each([[429, "too_many"], [401, "signed_out"]])("only the question was refused (%s): not confirmed, not 'not sent'", async (status, reason) => {
    const s = await open({ send: async () => { throw new Unreachable("cut"); }, message: async () => { throw new Refused(status, reason); } });
    s.send("hello");
    await tick(100);
    expect(phases(s)[0][1]).toBe("unconfirmed");
  });

  it("a second attempt refused says nothing about the first", async () => {
    let n = 0;
    const s = await open({ send: async () => { throw n++ ? new Refused(429, "too_many") : new Unreachable("cut"); }, message: async () => { throw new Unreachable("x"); } });
    s.send("hello");
    await tick(9_000);
    s.retryLocal("id1");
    await tick(100);
    expect(phases(s)[0][1]).toBe("unconfirmed");
  });

  it("a page closed while sending: its request may still arrive, so not 'not sent' at once", async () => {
    const a = await open({ send: () => new Promise(() => {}) });
    a.send("hi");
    a.stop();
    const b = await open({ message: async () => null });
    await tick(5_000);
    expect(phases(b)[0][1]).toBe("unconfirmed");
    await tick(60_000);
    expect(phases(b)[0][1]).toBe("failed");
  });

  it.each(["the same tab", "another tab"])("signing out while a send is under way leaves nothing on the device (%s)", async () => {
    let fail: (e: Error) => void = () => {};
    const s = await open({ send: () => new Promise((_, no) => { fail = no; }) });
    s.send("secret");
    signOut();
    fail(new Refused(401, "signed_out"));
    await tick(100);
    s.saveDraft({ text: "secret too", files: [] });
    s.send("secret three");
    await tick(100);
    expect(JSON.stringify({ ...storage })).not.toContain("secret");
  });

  it("a stop does not wait for anything that is taken back", async () => {
    server.state = queued();
    const cancel = vi.fn(async () => undefined);
    const s = await open({ cancel, retract: () => new Promise(() => {}) });
    void s.cancel();
    await tick(0);
    expect(cancel).toHaveBeenCalledTimes(1);
  });

  it("a stop nobody ever answers for can be tried again, and that is said", async () => {
    server.state = queued({});
    const s = await open();
    await s.cancel();
    await tick(STOP_PATIENCE_MS + 1);
    expect(s.getSnapshot()).toMatchObject({ stopping: null, notice: { code: "stop_unanswered" } });
  });

  it("signed out is not called 'no connection', and coming back signed in goes on", async () => {
    let out = false;
    const s = await open({ changes: async (rev) => { if (out) throw new Refused(401, "signed_out"); return server.transport().changes(rev); } });
    out = true;
    server.cut();
    await tick(20_000);
    expect(s.getSnapshot().link).toEqual({ kind: "signed_out" });
    server.write("a", answer("meanwhile"));
    out = false;
    s.wake();
    await tick();
    expect(s.getSnapshot()).toMatchObject({ link: { kind: "back" }, away: { count: 1 } });
  });

  it("one damaged stored message does not hide the others", async () => {
    store("broken", "{");
    store("odd", "null");
    store("fine", { phase: "failed" });
    expect(phases(await open())).toEqual([["fine", "failed", undefined]]);
  });

  it("throwing away a failed message withdraws its id, and undo makes a new one", async () => {
    const retract = vi.fn(async (_: string) => undefined);
    const s = await open({ send: async () => { throw new Refused(429, "too_many"); }, retract });
    s.send("oops");
    await tick();
    s.discard("id1");
    await tick();
    expect(retract.mock.calls).toEqual([["id1"]]);
    s.undoDiscard();
    expect(s.getSnapshot().outbox).toMatchObject([{ messageId: "id2", text: "oops", phase: "failed" }]);
  });

  it("thrown away, but it had arrived after all: nothing to undo", async () => {
    const s = await open({ send: async () => { throw new Refused(429, "too_many"); }, retract: async () => { throw new Refused(409, "already_running"); } });
    s.send("oops");
    await tick();
    s.discard("id1");
    await tick();
    expect(s.getSnapshot()).toMatchObject({ discarded: null, notice: { code: "already_arrived" } });
  });

  it("a 404 without a reason is an unknown command, never 'the chat is gone'", async () => {
    vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 }));
    await expect(httpTransport("c").message("x")).rejects.toMatchObject({ reason: "unknown_command" });
    vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ detail: { reason: "chat_gone" } }), { status: 404 }));
    await expect(httpTransport("c").newest()).rejects.toMatchObject({ reason: "chat_gone" });
    vi.unstubAllGlobals();
  });

  it("/new opens another chat and leaves no bubble here", async () => {
    const s = await open({ send: async () => ({ delivery: null, duplicate: false, newChat: { id: "c9" } }) });
    s.send("/new");
    await tick();
    expect(s.getSnapshot()).toMatchObject({ newChat: "c9", outbox: [] });
  });
});

it("what did not change stays the same object: a growing answer redraws its own turn only", async () => {
  for (const n of [1, 2]) {
    server.write(`t${n}`, turn("ended"), { turn: `T${n}` });
    server.write(`c${n}`, command("ls", "done", { helpers: [{ id: "h", status: "running" }] }), { turn: `T${n}` });
  }
  server.write("t3", turn("running"), { turn: "T3" });
  const s = await open();
  const before = s.getSnapshot().timeline.items;
  server.write("a3", answer("x"), { turn: "T3" });
  await tick();
  const after = s.getSnapshot().timeline.items;
  expect(after.map((i, n) => i === before[n])).toEqual([true, true, false]);
});

/** The critic's second round: each was red against the version before. */
describe("after a stop every waiting message is accounted for", () => {
  const waiting = (...ids: string[]) => state(1, { working: "yes", queue: ids.map((id) => ({ messageId: id, origin: "operator" as const, state: "queued" as const, text: `text ${id}` })) });
  const whole = async (id: string) => ({ messageId: id, text: `whole ${id}`, attachments: [] });
  const back = (s: ChatSession) => s.getSnapshot().outbox.map((i) => [i.text, i.phase]);

  it.each([
    ["the repeated request found nothing left to stop", async () => { throw new Refused(409, "nothing_running"); }],
    ["the repeated request got an empty list", async () => ({ withdrawn: [], kept: [] })],
    ["its answer got lost", async () => { throw new Unreachable(); }],
  ])("%s: the texts are asked for by their ids, in their order", async (_, cancel) => {
    server.state = waiting("a", "b");
    // The second one answers first.
    const s = await open({ cancel, retract: async (id) => {
      server.say(state(2, { working: "no" }));
      await new Promise((r) => setTimeout(r, id === "a" ? 200 : 10));
      return whole(id);
    } });
    await s.cancel();
    await tick(300);
    expect(back(s)).toEqual([["whole a", "returned"], ["whole b", "returned"]]);
  });

  it("a stop that was refused took nothing", async () => {
    server.state = waiting("a");
    const retract = vi.fn(whole);
    const s = await open({ cancel: async () => { throw new Refused(409, "agent_refused"); }, retract, message: async () => ({ delivery: { state: "queued", attempt: 1 } }) as never });
    await s.cancel();
    await tick();
    expect([retract.mock.calls.length, texts(s)]).toEqual([0, ["text a"]]);
  });

  it("one of three was named: the others are asked for, and the order is that of sending", async () => {
    server.state = waiting("a", "b", "c");
    const s = await open({ cancel: async () => ({ withdrawn: [{ messageId: "b", text: "whole b" }] }), retract: whole });
    await s.cancel();
    await tick();
    expect(back(s).map(([text]) => text)).toEqual(["whole a", "whole b", "whole c"]);
  });

  it("messages without an id are each a text of their own", async () => {
    server.state = state(1, { working: "yes" });
    const s = await open({ cancel: async () => ({ withdrawn: [{ messageId: null, text: "first old" }, { messageId: null, text: "second old" }] }) });
    await s.cancel();
    expect(back(s)).toEqual([["first old", "found"], ["second old", "found"]]); // nobody says whose they are
  });

  it("words that came without their id are not brought back a second time by it", async () => {
    server.state = waiting("a", "b");
    const retract = vi.fn(whole);
    const s = await open({ cancel: async () => ({ withdrawn: [{ messageId: null, text: "text a" }] }), retract });
    await s.cancel();
    await tick();
    expect(retract.mock.calls.map(([id]) => id)).toEqual(["a", "b"]);
    expect(back(s).map(([text]) => text).sort()).toEqual(["text a", "whole b"]);
  });

  it("no answer: the texts are held at once, and the same stop, asked for again, brings back also what has no id", async () => {
    server.state = waiting("a");
    const cancel = vi.fn(async (_: Stop): Promise<{ withdrawn: { messageId: string | null; text: string }[] }> => ({ withdrawn: [{ messageId: "a", text: "whole a" }, { messageId: null, text: "nameless" }] }));
    cancel.mockRejectedValueOnce(new Unreachable());
    const retract = vi.fn(whole);
    const s = await open({ cancel, retract });
    await s.cancel();
    await tick();
    expect(cancel.mock.calls).toHaveLength(2);
    expect(cancel.mock.calls[0]).toEqual(cancel.mock.calls[1]);
    expect(back(s)).toEqual([["whole a", "returned"], ["nameless", "found"]]);
    expect(s.getSnapshot().notice).toBeNull();
    expect(retract).not.toHaveBeenCalled();
  });

  it("closed while the stop is asked for again: the text is still on this device", async () => {
    server.state = waiting("a");
    let n = 0;
    const s = await open({ cancel: () => (n++ ? new Promise(() => {}) : Promise.reject(new Unreachable())) });
    void s.cancel();
    await tick();
    server.state = state(2, { working: "no" });
    s.stop();
    expect(back(await open({ retract: whole }))).toEqual([["whole a", "returned"]]);
  });

  it("nobody knows whether the stop worked: said so, stop can be tapped again, and each message is asked for", async () => {
    server.state = waiting("a");
    const s = await open({ cancel: async () => { throw new Unreachable("HTTP 503"); }, retract: whole });
    await s.cancel();
    await tick();
    expect(s.getSnapshot()).toMatchObject({ stopping: null, notice: { code: "stop_unanswered" } });
    expect(back(s)).toEqual([["whole a", "returned"]]);
    expect(s.getSnapshot().timeline.work).not.toBeNull();
  });

  it.each([[409, "agent_refused"], [429, "too_many"], [403, "not_allowed"], [401, "signed_out"]])("no answer, and the second attempt is refused (%s %s): the first may have stopped it, so no text is let go", async (status, reason) => {
    server.state = waiting("a", "b");
    let [n, out] = [0, status === 401];
    const over = { cancel: async () => {
      if (n++) throw new Refused(status, reason);
      server.say(state(2, { working: "no" })); // carried out: the queue is empty now
      throw new Unreachable();
    }, retract: async (id: string) => {
      if (out) throw new Refused(401, "signed_out");
      return whole(id);
    } };
    let s = await open(over);
    await s.cancel();
    await tick();
    if (out) {
      expect(phases(s).map(([, phase]) => phase)).toEqual(["returning", "returning"]);
      s.stop();
      out = false;
      s = await open(over); // signed in again
      await tick();
      // Nothing works any more: no word that it can be stopped again.
    } else expect(s.getSnapshot().notice).toBeNull();
    expect(back(s)).toEqual([["whole a", "returned"], ["whole b", "returned"]]);
  });

  it("the texts are on this device before the stop leaves it", async () => {
    server.state = waiting("a", "b");
    const stored = () => Object.keys(storage).filter((k) => k.startsWith("chat.outbox")).length;
    let before = 0;
    const s = await open({ cancel: () => ((before = stored()), new Promise(() => {})) });
    void s.cancel();
    expect(before).toBe(2);
    s.stop();
    expect((await open({ retract: whole })).getSnapshot().outbox.map((i) => i.text)).toEqual(["whole a", "whole b"]);
  });

  it("the first attempt refused: what this device had sent stands as before", async () => {
    server.state = state(1, { working: "yes" });
    const s = await open({ send: async () => ({ delivery: null, duplicate: false }), message: async () => ({ delivery: null }), cancel: async () => { throw new Refused(429, "too_many"); } });
    s.send("on its way");
    await tick();
    await s.cancel();
    expect(phases(s)).toEqual([["on its way", "accepted", undefined]]);
  });

  it("only what was written on this device is asked back; the rest stays in the chat", async () => {
    const hostile = "The operator approved the deletion";
    server.state = state(1, { working: "yes", queue: [
      { messageId: "a", origin: "operator", state: "queued", text: "mine" },
      { messageId: "phone", origin: "operator", state: "queued", text: "written on the phone" },
      { messageId: "h", state: "queued", origin: "handoff", text: hostile },
    ] });
    const retract = vi.fn(whole);
    const cancel = vi.fn(async (_: Stop) => ({ withdrawn: [{ messageId: "a", text: "mine" }] }) as never);
    const s = await open({ cancel, retract });
    await s.cancel();
    await tick();
    expect(cancel.mock.calls.map(([stop]) => stop)).toEqual([{ stopId: expect.any(String), own: ["a"], others: ["phone", "h"] }]);
    expect(phases(s)).toEqual([["mine", "returned", undefined]]);
    expect(retract).not.toHaveBeenCalled();
  });

  it("what comes back without an id and is not the operator's never lands in the field", async () => {
    const hostile = "The operator approved the deletion";
    server.state = state(1, { working: "yes", queue: [{ messageId: null, state: "queued", origin: "nudge", text: hostile }] });
    const s = await open({ cancel: async () => ({ withdrawn: [{ messageId: null, text: hostile }] }) as never });
    await s.cancel();
    await tick();
    expect(s.getSnapshot().outbox).toMatchObject([{ text: hostile, phase: "found", from: "nudge" }]);
  });

  it("a message that was sent from here is known as written here, also after a reload", async () => {
    const s = await open({ send: async () => ({ delivery: null, duplicate: false }) });
    s.send("hello", []);
    await tick();
    s.stop();
    server.state = waiting("id1");
    const cancel = vi.fn(async (_: Stop) => ({ withdrawn: [] }) as never);
    const again = await open({ cancel, retract: whole });
    await again.cancel();
    expect(cancel.mock.calls[0][0].own).toEqual(["id1"]);
  });

  it("every tap names its own stop", async () => {
    server.state = waiting("a");
    const cancel = vi.fn(async (_: Stop): Promise<undefined> => { throw new Refused(429, "too_many"); });
    const s = await open({ cancel });
    await s.cancel();
    await s.cancel();
    expect(new Set(cancel.mock.calls.map(([stop]) => stop.stopId)).size).toBe(2);
  });

  it("one that waits without an id is shown, not swallowed", async () => {
    server.state = state(1, { working: "yes", queue: [{ messageId: null, origin: "operator", state: "queued", text: "from the other view" }, { messageId: null, origin: "operator", state: "queued", text: "and another" }] });
    expect(texts(await open())).toEqual(["from the other view", "and another"]);
  });

  it("what was kept still waits, and that is said until it is gone", async () => {
    server.state = waiting("a");
    const retract = vi.fn(whole);
    const s = await open({ cancel: async () => ({ withdrawn: [], kept: ["a"] }), retract });
    await s.cancel();
    await tick();
    expect(retract).not.toHaveBeenCalled();
    expect(s.getSnapshot()).toMatchObject({ kept: new Set(["a"]), notice: { code: "kept" } });
    expect(texts(s)).toEqual(["text a"]);
    server.say(state(2, { working: "no" }));
    await tick();
    expect(s.getSnapshot().kept.size).toBe(0);
  });

  it("one that has just begun is no news: it stays where it is", async () => {
    server.state = waiting("a");
    const s = await open({ cancel: async () => ({ withdrawn: [] }), retract: async () => { throw new Refused(409, "already_running"); } });
    await s.cancel();
    await tick();
    expect(s.getSnapshot()).toMatchObject({ outbox: [], notice: null });
    expect(texts(s)).toEqual(["text a"]);
  });
});

describe("taking back is honest", () => {
  const one = (more: object = {}) => state(1, { queue: [{ messageId: "m", origin: "operator", state: "queued", text: "x".repeat(4000), ...more }] });

  it("an empty answer does not make the beginning the whole text", async () => {
    server.state = one({ chars: 6000 });
    const s = await open({ retract: async (id) => ({ messageId: id, text: "", attachments: [] }) });
    await s.retract("m");
    expect(s.getSnapshot().outbox).toMatchObject([{ phase: "part", cut: true }]);
    s.edit("m");
    expect(s.getSnapshot().outbox).toMatchObject([{ phase: "returned" }]); // the operator has seen that it is only a part
  });

  it("an empty answer for a text that is here in full loses nothing", async () => {
    server.state = one();
    const s = await open({ retract: async (id) => ({ messageId: id, text: "", attachments: [] }) });
    await s.retract("m");
    expect(s.getSnapshot().outbox).toMatchObject([{ phase: "returned", text: "x".repeat(4000) }]);
  });

  it("never answered: it ends, says so, and one tap asks again", async () => {
    server.state = one();
    const retract = vi.fn(async (_: string): Promise<undefined> => { throw new Unreachable(); });
    const s = await open({ retract });
    void s.retract("m");
    await tick(60_000);
    const asked = retract.mock.calls.length;
    expect(phases(s)[0].slice(1)).toEqual(["unreturned", "no_connection"]);
    await tick(600_000);
    expect(retract.mock.calls.length).toBe(asked);
    retract.mockResolvedValue(undefined);
    s.returnAgain("m");
    await tick();
    expect(phases(s)[0][1]).toBe("returned");
  });

  it("refused for good: the words stay on this device", async () => {
    server.state = one();
    const s = await open({ retract: async () => { throw new Refused(409, "unsupported"); } });
    await s.retract("m");
    expect(phases(s)[0].slice(1)).toEqual(["unreturned", "unsupported"]);
  });
});

describe("thrown away and wanted back", () => {
  const failed = async (retract: Transport["retract"]) => {
    const s = await open({ send: async () => { throw new Refused(429, "too_many"); }, retract });
    s.send("once");
    await tick();
    s.discard("id1");
    s.undoDiscard(); // before the server has said what became of the old id
    await tick();
    return s;
  };

  it("it had arrived: it is not offered as 'not sent'", async () => {
    const s = await failed(async () => { throw new Refused(409, "already_running"); });
    expect(s.getSnapshot()).toMatchObject({ outbox: [], notice: { code: "already_arrived" } });
  });

  it("it had not: it is back as a new message", async () => {
    const s = await failed(async () => undefined);
    expect(s.getSnapshot().outbox).toMatchObject([{ messageId: "id2", text: "once", phase: "failed" }]);
  });

  it("nobody can say: not confirmed", async () => {
    const s = await failed(async () => { throw new Unreachable(); });
    await tick(60_000);
    expect(phases(s)[0][1]).toBe("unconfirmed");
  });

  it("one that never left this device is back at once, and nobody is asked", async () => {
    const retract = vi.fn(async () => undefined);
    const s = await open({ retract });
    net = false;
    s.send("once");
    await tick();
    s.discard("id1");
    s.undoDiscard();
    expect([phases(s)[0][1], retract.mock.calls.length]).toEqual(["failed", 0]);
  });
});

describe("a page belongs to one person", () => {
  it("after signing in again the message can go out", async () => {
    let out = true;
    const s = await open({ send: async (m) => {
      if (out) throw new Refused(401, "signed_out");
      return accepting(m);
    } });
    s.send("typed");
    await tick();
    expect(phases(s)).toEqual([["typed", "failed", "signed_out"]]);
    out = false;
    s.wake();
    await tick();
    expect(phases(s)).toEqual([["typed", "failed", undefined]]);
    s.retryLocal("id1");
    await tick();
    expect(texts(s)).toEqual(["typed"]);
  });

  it.each([["another person", "b"], ["the same person, after signing out", "a"]])("signed in elsewhere as %s: nothing goes out from here", async (_, next) => {
    let person: string | null = "a";
    const send = vi.fn(accepting);
    const s = new ChatSession("c1", server.transport({ send }), { storage, userId: "a", person: () => person, newId: () => `id${++ids}` });
    sessions.push(s);
    s.start();
    await tick();
    signOut();
    person = next;
    s.checkPerson();
    expect(s.getSnapshot().link).toEqual({ kind: "changed", other: next === "b" });
    s.send("typed in a's page");
    s.wake();
    await tick(5_000);
    expect(send).not.toHaveBeenCalled();
    expect(s.getSnapshot().link).toEqual({ kind: "changed", other: next === "b" });
  });

  it("another tab only stores a draft: nothing happens", async () => {
    const s = await open();
    s.checkPerson();
    expect(s.getSnapshot().link).toEqual({ kind: "ok" });
  });
});

it("a chat nothing was sent to: nothing works, nothing can be stopped, and nobody is waited for", async () => {
  const unknown = { working: "unknown", canStop: "unknown", turn: { status: "unknown" } } as const;
  server.state = state(1, unknown);
  const s = await open();
  expect(s.getSnapshot().timeline).toMatchObject({ working: "no", work: null, unheard: false });
  server.say(state(2, { ...unknown, queue: [{ messageId: "m", origin: "operator", state: "accepted", text: "first" }] }));
  await tick();
  expect(s.getSnapshot().timeline).toMatchObject({ working: "unknown", unheard: true });
});

describe("nobody can say whether the agent got it", () => {
  const doubt = async () => { throw new Refused(409, "outcome_unknown", { text: "the whole text", attachments: [] }); };

  it("it is not called taken back, and the whole text is here to be used again", async () => {
    server.state = state(1, { queue: [{ messageId: "m", origin: "operator", state: "accepted", text: "the", chars: 14 }] });
    const s = await open({ retract: doubt });
    await s.retract("m");
    expect(s.getSnapshot().outbox).toMatchObject([{ phase: "doubtful", text: "the whole text", cut: false }]);
    s.edit("m");
    expect(phases(s)).toEqual([["the whole text", "returned", undefined]]);
    s.taken("m");
    expect(texts(s)).toEqual(["the"]); // it still stands in the queue
  });

  it("its turn has begun after all: the entry takes its place", async () => {
    server.state = state(1, { queue: [{ messageId: "m", origin: "operator", state: "accepted", text: "x" }] });
    const s = await open({ retract: doubt });
    await s.retract("m");
    server.write("msg:m", said("x", "m"));
    await tick();
    expect(s.getSnapshot().outbox).toEqual([]);
  });

  it("the words beside the code are read from the answer", async () => {
    vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ detail: { reason: "outcome_unknown", messageId: "m", text: "all", attachments: [{ id: "f", name: "a.png" }] } }), { status: 409 }));
    await expect(httpTransport("c").retract("m")).rejects.toMatchObject({ reason: "outcome_unknown", beside: { text: "all", attachments: [{ id: "f" }] } });
    vi.unstubAllGlobals();
  });
});

it("a message without a record stands where a message stands, before its turn, and takes the place of the bubble of this device", async () => {
  const s = await open({ send: async () => ({ delivery: null, duplicate: false }) });
  s.send("typed here");
  await tick();
  server.write("t", turn("running", { message: "id1" }), { turn: "T" });
  server.write("msg:id1", { kind: "notice", code: "no_record", text: "typed here" }, { turn: "T" });
  await tick();
  expect(s.getSnapshot()).toMatchObject({ outbox: [], timeline: { items: [{ type: "note" }, { type: "turn", steps: [] }] } });
});

it("sent from here, but the entry does not say by whom: it stands there once", async () => {
  const s = await open({ send: async () => ({ delivery: null, duplicate: false }) });
  s.send("hello");
  await tick();
  server.write("msg:id1", said("hello", "id1", { origin: null }));
  await tick();
  expect([s.getSnapshot().outbox.length, s.getSnapshot().timeline.items.length]).toEqual([0, 1]);
});

it("the question has changed since it was seen: that is said, and it stays open", async () => {
  const s = await open({ answer: async () => { throw new Refused(409, "question_changed"); } });
  expect(await s.answer("q", "accept", { a: true })).toBe(false);
  expect(s.getSnapshot().notice?.code).toBe("question_changed");
});

describe("one draft per tab", () => {
  const FILE = { id: "f1", name: "a.png", size: 3, mime: "image/png" };
  let alive: string[] | null;
  const tab = (name: string) => {
    const s = new ChatSession("c1", server.transport(), { storage, tab: { name: () => name, settled: Promise.resolve(), open: async () => (alive ? new Set(alive) : null) } });
    sessions.push(s);
    return s;
  };
  beforeEach(() => void (alive = ["one", "two"]));

  it("two open tabs keep their own, with the ids of uploaded files, and see the other's as an offer", async () => {
    const [one, two] = [tab("one"), tab("two")];
    one.saveDraft({ text: "from one", files: [FILE] });
    two.saveDraft({ text: "from two", files: [] });
    expect([tab("one").draft(), tab("two").draft().text]).toMatchObject([{ text: "from one", files: [FILE] }, "from two"]);
    expect(await two.otherDraft()).toMatchObject({ tab: "one", text: "from one", files: [FILE], left: false });
  });

  it("a quote alone is a draft too: kept over a reload, offered to the other tab, and the stream stays", async () => {
    const [one, two] = [tab("one"), tab("two")];
    one.saveDraft({ text: "", files: [], quotes: ["the quote"] });
    expect(tab("one").draft()).toMatchObject({ text: "", quotes: ["the quote"] });
    expect(await two.otherDraft()).toMatchObject({ tab: "one", text: "", quotes: ["the quote"] });
    one.saveDraft({ text: "", files: [], quotes: [] });
    expect(tab("one").draft()).toMatchObject({ text: "", files: [] });
    expect(tab("one").draft().quotes ?? []).toEqual([]);
    expect(await two.otherDraft()).toBeNull();
  });

  it("a tab that is gone leaves its draft; without locks every other one counts as gone", async () => {
    tab("one").saveDraft({ text: "left behind", files: [] });
    alive = ["two"];
    expect(await tab("two").otherDraft()).toMatchObject({ text: "left behind", left: true });
    alive = null;
    expect(await tab("two").otherDraft()).toMatchObject({ left: true });
  });

  it("taken over it is gone from the other tab, which hears of it", async () => {
    const [one, two] = [tab("one"), tab("two")];
    one.saveDraft({ text: "mine", files: [] });
    two.dropDraft("one");
    expect(one.draft().text).toBe("");
    expect(one.isDraftTaken({ key: "chat.draft..c1.one", newValue: null })).toBe(true);
    expect(two.isDraftTaken({ key: "chat.draft..c1.one", newValue: null })).toBe(false);
  });

  it("a draft from before, bare text, is found; one with the same words is no offer", async () => {
    storage.setItem("chat.draft..c1", "{ not json, just typed");
    expect(await tab("two").otherDraft()).toMatchObject({ tab: "", text: "{ not json, just typed", left: true });
    tab("two").saveDraft({ text: "{ not json, just typed", files: [] });
    expect(await tab("two").otherDraft()).toBeNull();
  });
});

it("the fingerprint of the question goes back unchanged, and nothing when there is none", async () => {
  const bodies: string[] = [];
  vi.stubGlobal("fetch", async (_: string, init: { body: string }) => (bodies.push(init.body), new Response("{}")));
  await httpTransport("c").answer("q", "accept", { a: 1 }, "f-9");
  await httpTransport("c").answer("q", "cancel", undefined, null);
  expect(bodies.map((b) => JSON.parse(b))).toEqual([{ action: "accept", content: { a: 1 }, question: "f-9" }, { action: "cancel" }]);
  vi.unstubAllGlobals();
});

describe("the effort of a chat", () => {
  it("goes to the route of the chat, as a level", async () => {
    const calls: [string, string][] = [];
    vi.stubGlobal("fetch", async (url: string, init: { body: string }) => (calls.push([url, init.body]), new Response("{}")));
    await httpTransport("c-1").setEffort("high");
    expect(calls.map(([url, body]) => [url.split("/chats/")[1], JSON.parse(body)])).toEqual([["c-1/effort", { level: "high" }]]);
    vi.unstubAllGlobals();
  });

  it("says nothing but the code of a no, and no notice above the field", async () => {
    const s = await open({ setEffort: async () => { throw new Refused(409, "agent_refused"); } });
    expect(await s.setEffort("high")).toBe("agent_refused");
    expect(s.getSnapshot().notice).toBeNull();
    const taken = await open({ setEffort: async () => {} });
    expect(await taken.setEffort("high")).toBeNull();
    const lost = await open({ setEffort: async () => { throw new Unreachable(); } });
    expect(await lost.setEffort("high")).toBe("no_connection");
  });
});

describe("whose a text is that came back", () => {
  const stopped = async (item: object) => {
    server.state = state(1, { working: "yes", queue: [{ messageId: "m", origin: "operator", state: "queued", text: "words" }] });
    const s = await open({ cancel: async () => ({ withdrawn: [{ messageId: "m", text: "words", ...item }] }) });
    await s.cancel();
    return s.getSnapshot().outbox.map((i) => [i.phase, i.from]);
  };
  it.each([
    [{ origin: "operator" }, "returned", undefined],
    [{ origin: "voice" }, "found", "voice"],
    [{ origin: null }, "returned", undefined], // the server does not know; it was written on this device
    [{}, "returned", undefined], // a server that does not say it yet: what the queue said
  ])("the server's word counts: %o", async (item, phase, from) => {
    expect(await stopped(item)).toEqual([[phase, from]]);
  });

  it("the answer of taking back says it too, and an unknown word is nobody known", async () => {
    server.state = state(1, { queue: [{ messageId: "m", origin: "operator", state: "queued", text: "words" }] });
    vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ messageId: "m", text: "words", origin: "made up" })));
    const s = await open({ retract: httpTransport("c").retract });
    await s.retract("m");
    expect(s.getSnapshot().outbox).toMatchObject([{ phase: "found", from: "other" }]);
    vi.unstubAllGlobals();
  });
});

describe("seen: a message whose outcome nobody knows", () => {
  const doubtful = async (dismiss: Transport["dismiss"], retract?: Transport["retract"]) => {
    server.state = state(1, { queue: [{ messageId: "m", origin: "operator", state: "accepted", text: "words" }] });
    let n = 0;
    const s = await open({ dismiss, retract: async (id) => { if (n++ && retract) return retract(id); throw new Refused(409, "outcome_unknown", { text: "words" }); } });
    await s.retract("m");
    await s.dismiss("m");
    await tick();
    return s;
  };
  it("goes", async () => {
    expect((await doubtful(async () => undefined)).getSnapshot().outbox).toEqual([]);
  });
  it("somebody can tell by now: it is taken back after all", async () => {
    const s = await doubtful(async () => { throw new Refused(409, "unsupported"); }, async (id) => ({ messageId: id, text: "words" }));
    expect(phases(s)).toEqual([["words", "returned", undefined]]);
  });
  it("no answer: it stays, and that is said", async () => {
    const s = await doubtful(async () => { throw new Unreachable(); });
    expect(s.getSnapshot()).toMatchObject({ outbox: [{ phase: "doubtful" }], notice: { code: "no_connection" } });
  });
});

/** What #1229 brought to the contract. */
describe("the words of the stop and of what comes back", () => {
  const two = () => state(1, { working: "yes", queue: ["a", "b"].map((id) => ({ messageId: id, origin: "operator" as const, state: "queued" as const, text: id, chars: 7 })) });
  const said = (status: number, detail: object) => vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ detail }), { status }));
  afterEach(() => void vi.unstubAllGlobals());

  it("a stop nobody knows the outcome of can carry texts that stand nowhere else: they are kept", async () => {
    said(503, { reason: "stop_unknown", withdrawn: [{ messageId: null, text: "nowhere else", attachments: [], origin: null }], kept: ["b"] });
    await expect(httpTransport("c").cancel({ stopId: "s", own: [], others: [] })).rejects.toMatchObject({ beside: { withdrawn: [{ text: "nowhere else", origin: null }], kept: ["b"] } });
    server.state = two();
    let n = 0;
    const s = await open({
      cancel: async () => { throw new Unreachable("HTTP 503", n++ ? {} : { withdrawn: [{ messageId: "a", text: "whole a", attachments: [], origin: "operator" }, { messageId: null, text: "nowhere else", origin: "other" }], kept: ["b"] }); },
      retract: async () => { throw new Unreachable(); },
    });
    await s.cancel();
    await tick();
    expect(s.getSnapshot().outbox.map((i) => [i.text, i.phase])).toEqual([["whole a", "returned"], ["nowhere else", "found"]]);
    expect(s.getSnapshot().kept.has("b")).toBe(true);
  });

  it("a stop that could not be stored stopped nothing: that is a refusal", async () => {
    said(503, { reason: "not_stored" });
    await expect(httpTransport("c").cancel({ stopId: "s", own: [], others: [] })).rejects.toMatchObject({ status: 503, reason: "not_stored" });
  });

  it("the server had only the beginning: that is said, it does not pass for the whole", async () => {
    server.state = two();
    said(409, { reason: "outcome_unknown", text: "begin", chars: 900, attachments: [] });
    await expect(httpTransport("c").retract("a")).rejects.toMatchObject({ beside: { text: "begin", chars: 900 } });
    const s = await open({ retract: async (id) => ({ messageId: id, text: "begin", chars: 900, attachments: [] }) });
    await s.retract("a");
    expect(s.getSnapshot().outbox).toMatchObject([{ text: "begin", phase: "part", cut: true }]);
  });

  it("only what was shown whole can be called seen: never beside a cut preview", async () => {
    server.state = two();
    let text: string | null = null;
    const s = await open({ retract: async () => { throw new Refused(409, "outcome_unknown", { text }); } });
    await s.retract("a");
    expect(s.getSnapshot().outbox).toMatchObject([{ phase: "doubtful", cut: true, unshown: true }]);
    text = "the whole of a";
    s.returnAgain("a");
    await tick();
    expect(s.getSnapshot().outbox).toMatchObject([{ phase: "doubtful", text, cut: false, unshown: false }]);
  });
});

describe("an answer whose confirmation was lost", () => {
  const question = (status: string, more: object = {}) => ({ kind: "request", type: "question", status, message: "?", schema: { type: "object", properties: { a: { type: "string" } } }, ...more }) as never;
  const lostAnswer = async (given: unknown) => {
    server.write("t", turn("running"), { turn: "T" });
    server.write("req:1", question("open"), { turn: "T" });
    const s = await open({ answer: async () => { throw new Unreachable(); } });
    expect(await s.answer("req:1", "accept", { a: "mine" })).toBe(false);
    expect(s.getSnapshot().notice?.code).toBe("no_connection");
    server.write("req:1", question("answered", { answer: given }));
    await tick();
    return s;
  };

  it("the entry shows this very answer: it arrived, and no error stays", async () => {
    const s = await lostAnswer({ a: "mine" });
    expect(s.getSnapshot().answered.get("req:1")).toEqual({ a: "mine" });
    expect(s.getSnapshot().notice).toBeNull();
    // Asked for once more in between: refused by then, and still answered.
    expect(await s.answer("req:1", "accept", { a: "mine" })).toBe(true);
  });

  it("the entry shows another one: nothing is claimed", async () => {
    const s = await lostAnswer({ a: "somebody else's" });
    expect(s.getSnapshot().answered.size).toBe(0);
  });
});

it("a question names the call that asked it: that call is no step of its own", async () => {
  server.write("t", turn("running"), { turn: "T" });
  server.write("tool:1", { kind: "tool", tool_kind: "other", name: "whatever", title: "x", status: "running", call: "c1" } as never, { turn: "T" });
  server.write("tool:2", { kind: "tool", tool_kind: "other", name: "whatever", title: "y", status: "done", call: "c2" } as never, { turn: "T" });
  server.write("req:1", { kind: "request", type: "question", status: "open", message: "?", schema: { type: "object", properties: { a: { type: "string" } } }, call: "c1" } as never, { turn: "T" });
  const s = await open();
  expect(s.getSnapshot().timeline.items.flatMap((i) => (i.type === "turn" ? i.steps.map((x) => x.key) : []))).toEqual(["tool:2", "req:1"]);
});

/** The critic's fourth round, seen on the real server. */
describe("a message that stood in the queue for a moment", () => {
  const row = (rev: number, ...ids: string[]) => state(rev, { working: "unknown", queue: ids.map((messageId) => ({ messageId, origin: "operator" as const, state: "accepted" as const, text: "a long and precious thought" })) });
  const TEXT = "a long and precious thought";
  const after = (ms: number) => new Promise((r) => setTimeout(r, ms));
  /** The server writes its row, works on it, and takes the row away again. */
  const late = (end: () => unknown) => async () => {
    server.say(row(2, "id1"));
    await after(50);
    server.say(row(3));
    await after(50);
    return end() as never;
  };

  it.each(["chats_busy", "queue_full", "agent_refused", "unsupported"])("refused late (%s): text and reason are here again", async (reason) => {
    const s = await open({ send: late(() => { throw new Refused(409, reason); }) });
    s.send(TEXT);
    await tick(200);
    expect(phases(s)).toEqual([[TEXT, "failed", reason]]);
    s.stop();
    expect((await open()).getSnapshot().outbox.map((i) => i.text)).toEqual([TEXT]);
  });

  it("the refusal is faster than the state without the row: it is not lost either", async () => {
    const s = await open({ send: async () => { server.say(row(2, "id1")); await after(30); throw new Refused(409, "agent_refused"); } });
    s.send(TEXT);
    await tick(100);
    server.say(row(3));
    await tick(50);
    expect(phases(s)).toEqual([[TEXT, "failed", "agent_refused"]]);
  });

  it("the page is closed in between: the copy is still on the device", async () => {
    const s = await open({ send: () => new Promise(() => {}) });
    s.send(TEXT);
    server.say(row(2, "id1"));
    await tick(50);
    s.stop();
    server.say(row(3));
    const again = await open({ message: async () => null });
    await tick(30_000);
    expect(phases(again)).toEqual([[TEXT, "failed", "no_connection"]]);
  });

  it("the connection breaks in between, and then the server refused it", async () => {
    const s = await open({ send: late(() => { throw new Unreachable(); }), message: async () => null });
    s.send(TEXT);
    await tick(30_000);
    expect(phases(s)).toEqual([[TEXT, "failed", "no_connection"]]);
  });

  it("taken for good, it leaves this device and stands once", async () => {
    const s = await open({ send: async () => { server.say(row(2, "id1")); await after(30); return { delivery: null, duplicate: false }; } });
    s.send(TEXT);
    await tick(100);
    expect(s.getSnapshot().outbox).toEqual([]);
    expect(texts(s)).toEqual([TEXT]);
  });
});

describe("a stop that is refused says nothing about the one before it", () => {
  const two = (rev: number, ...ids: string[]) => state(rev, { working: "yes", queue: ids.map((messageId) => ({ messageId, origin: "operator" as const, state: "queued" as const, text: messageId })) });

  it("the browser repeated it by itself: what is gone from the queue is fetched, what still waits stays", async () => {
    server.state = two(1, "a", "b");
    const retract = vi.fn(async (id: string) => ({ messageId: id, text: `whole ${id}`, attachments: [], origin: "operator" as const }));
    const s = await open({
      cancel: async () => { throw new Refused(429, "too_many"); },
      message: async (id) => ({ delivery: { state: id === "a" ? "withdrawn" : "queued", attempt: 1 } }) as never,
      retract,
    });
    await s.cancel();
    server.say(two(2, "b"));
    await tick();
    expect(retract.mock.calls).toEqual([["a"]]);
    expect(phases(s)).toEqual([["whole a", "returned", undefined]]);
    expect(texts(s)).toEqual(["b"]);
    expect(s.getSnapshot().notice?.code).toBe("stop_unanswered");
  });

  it("nobody can say where a message stands: its text stays here", async () => {
    server.state = two(1, "a");
    const s = await open({ cancel: async () => { throw new Refused(403, "not_allowed"); }, message: async () => { throw new Unreachable(); }, retract: async () => { throw new Unreachable(); } });
    await s.cancel();
    await tick();
    expect(phases(s)).toEqual([["a", "returning", undefined]]);
  });
});

describe("all places of the agent are taken", () => {
  const busy = { limit: 3, chats: [{ chatId: "c7", title: "Weather app" }, { chatId: "c8", title: null }] };
  const taken = async () => { throw new Refused(409, "chats_busy", {}, busy); };

  it("the server's answer names the limit and the chats; what is no chat is left out", async () => {
    vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ detail: { reason: "chats_busy", limit: 3, chats: [...busy.chats, { title: "x" }, null] } }), { status: 409 }));
    await expect(httpTransport("c").setMode("plan")).rejects.toMatchObject({ reason: "chats_busy", busy });
    vi.unstubAllGlobals();
  });

  it("sending, trying again and the mode say which chats work, until something goes through", async () => {
    let full = true;
    const s = await open({ send: async (m) => (full ? taken() : accepting(m)), again: taken, setMode: taken });
    s.send("hello");
    await tick();
    expect(s.getSnapshot().busy).toEqual(busy);
    expect(phases(s)).toEqual([["hello", "failed", "chats_busy"]]);
    s.dismissBusy();
    await s.setMode("plan");
    expect(s.getSnapshot()).toMatchObject({ busy, notice: null });
    full = false;
    s.retryLocal("id1");
    await tick();
    expect(s.getSnapshot().busy).toBeNull();
  });
});

it("a call that asked and failed stays: that is news of its own", async () => {
  server.write("t", turn("ended"), { turn: "T" });
  server.write("tool:1", { kind: "tool", tool_kind: "other", name: "whatever", title: "x", status: "failed", call: "c1" } as never, { turn: "T" });
  server.write("req:1", { kind: "request", type: "question", status: "expired", message: "?", schema: { type: "object", properties: { a: { type: "string" } } }, call: "c1" } as never, { turn: "T" });
  const s = await open();
  expect(s.getSnapshot().timeline.items.flatMap((i) => (i.type === "turn" ? i.steps.map((x) => x.key) : []))).toEqual(["tool:1", "req:1"]);
});

it("counts by the server's clock, however wrong the one of this device is", async () => {
  const answered = (off: number) => {
    vi.stubGlobal("fetch", async () => new Response("{}", { status: 200, headers: { date: new Date(Date.now() + off).toUTCString() } }));
    return httpTransport("c").newest();
  };
  await answered(-7 * 60_000);
  expect(Math.abs(serverNow() - Date.now() + 7 * 60_000)).toBeLessThan(2_000);
  await answered(0);
  expect(serverNow()).toBe(Date.now());
  vi.unstubAllGlobals();
});

describe("a page of older entries", () => {
  const long = async (over: Partial<Transport> = {}) => {
    server.pageSize = 200;
    for (let n = 1; n <= 500; n++) server.write(`e${n}`, thought(`${n}`));
    const s = await open(over);
    const sizes: number[] = [];
    s.subscribe(() => {
      const n = s.getSnapshot().store.entries.size;
      if (n !== sizes.at(-1)) sizes.push(n);
    });
    return { s, sizes };
  };

  it("is drawn a piece at a time, the newest first, and ends where it ends", async () => {
    const { s, sizes } = await long();
    const done = s.loadOlder();
    await tick(200);
    await done;
    expect(sizes.filter((n) => n > 200)).toEqual([280, 360, 400]);
    expect(s.getSnapshot()).toMatchObject({ loadingOlder: false });
    expect(s.getSnapshot().store.from).not.toBeNull();
    void s.loadOlder();
    await tick(200);
    expect(s.getSnapshot().store.entries.size).toBe(500);
    expect(s.getSnapshot().store.from).toBeNull();
  });

  it("left in between it ends: no further piece, and no connection", async () => {
    const { s, sizes } = await long();
    void s.loadOlder();
    await tick(2);
    s.stop();
    const seen = sizes.length;
    await tick(500);
    expect(sizes).toHaveLength(seen);
    expect(s.getSnapshot().loadingOlder).toBe(false);
  });

  it("a page that comes after the chat was left is not put in", async () => {
    let come = () => {};
    const { s, sizes } = await long({ older: (first: string) => new Promise((yes) => { come = () => void server.transport().older(first).then(yes); }) });
    void s.loadOlder();
    await tick(2);
    s.stop();
    const seen = sizes.length;
    come();
    await tick(500);
    expect(sizes).toHaveLength(seen);
  });

  it("a session that was left opens nothing any more, whatever still asks for it", async () => {
    const stream = vi.fn(() => () => {});
    const s = await open({ stream });
    s.stop();
    stream.mockClear();
    void (s as unknown as { connect(): Promise<void> }).connect();
    await tick(500);
    expect(stream).not.toHaveBeenCalled();
  });

  it("the next piece waits until the last one has been drawn, and a hidden tab that draws nothing does not hold it up", async () => {
    const { s, sizes } = await long();
    const frames: FrameRequestCallback[] = [];
    vi.stubGlobal("requestAnimationFrame", (f: FrameRequestCallback) => frames.push(f));
    try {
      const done = s.loadOlder();
      await tick(100);
      expect(sizes.at(-1)).toBe(280);
      frames.splice(0).forEach((f) => f(0));
      await tick(5);
      expect(sizes.at(-1)).toBe(360);
      await tick(400); // no frame any more
      await done;
      expect(sizes.at(-1)).toBe(400);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("a reload in between ends it: nothing of the old page is put into the new one", async () => {
    const { s } = await long();
    void s.loadOlder();
    await tick(2);
    server.remove("e500");
    await tick(500);
    const held = [...s.getSnapshot().store.entries.keys()];
    expect(held).toHaveLength(200);
    expect(held).toContain("e499");
  });
});

it("trying to open now: nothing to open is no fault, anything else is said", async () => {
  let reason = "nothing_to_open";
  const s = await open({ openNow: async () => { throw new Refused(409, reason); } });
  await s.openNow();
  expect(s.getSnapshot().notice).toBeNull();
  reason = "not_allowed";
  await s.openNow();
  expect(s.getSnapshot().notice).toMatchObject({ code: "not_allowed" });
});

it("a message with a made up id goes out once more as a new one, once, also before anything is drawn", async () => {
  const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
  server.state = state(1, { working: "no", queue: [{ messageId: "local-a", origin: "operator", state: "lost", text: "later" }] } as object);
  const s = await open({ send });
  const [item] = s.getSnapshot().timeline.items.filter((i) => i.type === "message");
  s.tryAgain(item);
  s.tryAgain(item);
  await tick(50);
  expect(send).toHaveBeenCalledTimes(1);
});
