/**
 * An open chat: loads it, keeps the live stream, catches up after a dead zone
 * and carries the operator's commands. Framework-free; `useChat` puts it into
 * React. Everything shown about the agent comes from `buildTimeline`; what
 * lives here is only what this device knows about itself (its connection, its
 * unsent messages, a command under way).
 */
import { createOutbox, type HeldStop, type Outbox, type Draft, type OtherDraft, type OutboxItem, type Told } from "./outbox";
import { EMPTY, comparePosition, reduce, visibleEntries, type ChatAction, type ChatStore, type Position } from "./store";
import { buildTimeline, isReadable, waitingOf, type MessageItem, type Timeline } from "./timeline";
import type { Tab } from "./tab";
import { type Busy, Refused, Unreachable, type StreamFrame, type Transport, type Withdrawn, type Stop, type Stopped } from "./transport";
import type { SentAttachment } from "./types";

/** Shorter interruptions are not worth a word. */
/** A message refused for these comes back without its files. */
const DROPS_FILES = new Set(["attachment_unknown", "attachments_unsupported"]);

export const LOST_GRACE_MS = 3_000;
/** How long a message without an answer says "sending" before it says that
 *  nobody has confirmed it. */
export const UNCONFIRMED_AFTER_MS = 8_000;
export const UNDO_MS = 6_000;
/** How long "reconnected" stands when nothing was missed. */
export const BACK_MS = 5_000;
/** The server says something at least every 15 s. */
const QUIET_MS = 17_000;
/** Asking again goes 2, 4, 8 … seconds, at most every minute, and ends; the
 *  next connection begins anew. */
const ASK_BASE_MS = 2_000;
const ASK_MAX_MS = 60_000;
const ASK_TRIES = 15;
/** Taking back says after this many (half a minute) that nobody answers. */
const RETURN_TRIES = 4;
/** After this long without its entry the server is asked what became of an
 *  accepted message, then after twice as long, and so on. */
const ACCEPTED_KEPT_MS = 60_000;
const ACCEPTED_ASKED = 5;
/** Whether the agent got a message that stands as accepted in the queue, the
 *  server finds out only when it is asked. */
const AWAY_ASK_MS = 10_000;
/** An attempt of a page that is gone can still arrive for this long. */
const LATE_MS = 20_000;
/** A stop nobody says anything about can be tried again after this. */
export const STOP_PATIENCE_MS = 60_000;
/** The live stream has said nothing for so long after it was opened: ordinary
 *  requests ask what is new, until it speaks. A browser allows six connections
 *  to one address, so in a seventh tab it can wait for ever. */
const POLL_FIRST_MS = 4_000;
const POLL_BUSY_MS = 5_000;
const POLL_MS = 15_000;
/** A quiet chat is asked about less and less often. */
const POLL_MAX_MS = 60_000;
/** After something was sent: its place in the queue is known by then. */
const POLL_SENT_MS = 500;
/** Of one catching up; what is left comes with the next. */
const CHANGE_PAGES = 20;
/** So often it is asked whether the chats that had all the places still work. */
const BUSY_MS = 5_000;
/** A tab nobody has looked at for so long gives its stream back: a browser has six
 *  connections to one address over HTTP/1.1, and a phone has a battery. */
export const HIDDEN_MS = 30_000;
/** Something of this tab is still on its way: so often it is looked at again. */
const HIDDEN_AGAIN_MS = 5_000;
/** So often a stop that could not leave is tried again. */
/** So many older entries are drawn in one go. */
const DRAWN_AT_ONCE = 80;
const HELD_MS = 5_000;
/** So long after the press a stop may still mean "whatever runs". */
const FRESH_MS = 5_000;
const FRAME_MS = 16;
/** Resolves once a frame has been drawn. A timer alone does not say that: on a slow
 *  phone several of them come before the next frame, and the finger waits for all. A
 *  hidden tab draws none: there the timer has to do. */
const drawn = (): Promise<void> => new Promise((resolve) => {
  const late = setTimeout(resolve, 10 * FRAME_MS);
  if (typeof requestAnimationFrame === "function") requestAnimationFrame(() => setTimeout(() => (clearTimeout(late), resolve())));
});
const RETRY_BASE_MS = 1_000;
const RETRY_MAX_MS = 15_000;

export type Link =
  | { kind: "ok" }
  /** `since`: what is on screen is as of then. */
  | { kind: "lost"; since: number }
  /** The sign-in ran out or was ended. Not tried again by itself. */
  | { kind: "signed_out"; /** Signed out on purpose: nothing typed here is stored any more. */ forgotten?: boolean }
  /** Somebody signed out and in again in another tab, perhaps as another
   *  person (`other`): this page belongs to nobody any more and must be loaded
   *  again. */
  | { kind: "changed"; other: boolean }
  /** Everything since the interruption is here. `reloaded`: the chat had to be
   *  loaded again, so nothing can be said about what was missed. */
  | { kind: "back"; reloaded: boolean };

/** What came in while the connection was gone. */
export interface Away {
  count: number;
  /** The key of the first new entry, in the order of the chat. */
  firstKey: string;
}

export interface Notice {
  code: string;
  at: number;
  /** The request it is about. */
  of?: string;
}

export interface ChatSnapshot {
  store: ChatStore;
  timeline: Timeline;
  /** The first page could not be loaded; it is tried again by itself. */
  loadFailed: string | null;
  loadingOlder: boolean;
  link: Link;
  /** Looked at again after a while: what it shows is from before, and the newer
   *  is on its way. Nothing of it may be said as if it were now. */
  rereading: boolean;
  away: Away | null;
  outbox: OutboxItem[];
  /** Raised by everything the operator sends here: they want to see it. Not by
   *  loading, not by the agent, and not by another device of theirs. */
  went: number;
  /** Discarded just now, can still be brought back. */
  discarded: OutboxItem | null;
  /** Server messages this device is sending again right now. */
  retrying: ReadonlySet<string>;
  /** Messages a stop could not take back: they still wait. */
  kept: ReadonlySet<string>;
  /** What this device asked to stop (`Timeline.work`), until its end arrives. */
  stopping: string | null;
  /** Of what works, a stop went out and nobody knows whether it arrived
   *  (`Timeline.work`): until that is over, or a stop is answered. */
  stopOpen: string | null;
  /** What a stop was asked for that could not leave the device: it goes out with
   *  the first connection, for exactly this turn (`Timeline.work`). */
  stopHeld: string | null;
  /** What was said once and read on this device. */
  /** Keys of messages whose words went out once more as a new message. */
  resent: ReadonlySet<string>;
  told: Record<Told, boolean>;
  /** Requests whose entry shows the answer this device gave, by their key:
   *  it arrived, whatever became of its confirmation. */
  answered: ReadonlyMap<string, Record<string, unknown>>;
  /** A command that failed, as a code. */
  notice: Notice | null;
  /** The last command found no place: these chats work. Until one goes through. */
  busy: Busy | null;
  /** `/new` or `/clear` opened this chat: go there. */
  newChat: string | null;
}

export interface SessionOptions {
  /** Who is signed in: unsent messages belong to a person. */
  userId?: string;
  /** Who is signed in on this device right now; `null` = nobody. */
  person?: () => string | null;
  /** This tab among the open ones; without it every page is the only one. */
  tab?: Tab;
  storage?: Storage | null;
  online?: () => boolean;
  now?: () => number;
  newId?: () => string;
}

const lastStopOf = (s: ChatStore): string | null => s.state?.lastStop?.at ?? null;
const reasonOf = (e: unknown): string => (e instanceof Refused ? e.reason : "no_connection");
const isSignedOut = (e: unknown): boolean => e instanceof Refused && e.status === 401;
const askDelay = (tries: number) => Math.min(ASK_BASE_MS * 2 ** tries, ASK_MAX_MS);
/** On their way from the server to the field: not shown as sent any more. */
const RETURNING = new Set<OutboxItem["phase"]>(["returning", "returned", "unreturned", "part", "doubtful", "found"]);
const isReturning = (i: OutboxItem) => RETURNING.has(i.phase);

/** The very answer that was given. */
const sameAnswer = (given: unknown, content: Record<string, unknown>): boolean => {
  const said = (given ?? {}) as Record<string, unknown>;
  const keys = Object.keys(content);
  return typeof said === "object" && keys.length > 0 && Object.keys(said).length === keys.length && keys.every((k) => JSON.stringify(said[k]) === JSON.stringify(content[k]));
};

/** An id a person's message can be named by. One that came in without an id has a
 *  made up one (`local-…`, chat-journal.md): the server takes nothing back by it,
 *  and sends nothing again. */
export const isNamed = (id: string | null): id is string => !!id && !id.startsWith("local-");

/** Its turn has begun after all. */
const hasEntry = (s: ChatStore, messageId: string) => [...s.entries.values()].some((e) => e.key === `msg:${messageId}`);

/** Whose a text is that came back: the server's word if it has one, else what is
 *  known here. `null` is no word: the SERVER does not know, for example of a
 *  message that a stop was faster than. `undefined` = the operator's own. */
const whoseIs = (said: Pick<Withdrawn, "origin"> | undefined, known: OutboxItem["from"]): OutboxItem["from"] =>
  !said?.origin ? known : said.origin === "operator" ? undefined : said.origin;

/** What is known of a message that waits: enough to ask for the rest. */
type Waiting = Pick<OutboxItem, "messageId" | "text" | "cut" | "attachments" | "from">;

export class ChatSession {
  private snap: ChatSnapshot;
  private readonly listeners = new Set<() => void>();
  private readonly outboxStore: Outbox;
  private readonly online: () => boolean;
  private readonly now: () => number;
  private readonly newId: () => string;
  /** Raised by every (re)connect and by `stop`: late answers are ignored. */
  private generation = 0;
  private running = false;
  private closeStream: (() => void) | null = null;
  private heardAt = 0;
  private stopSeen: string | null = null;
  /** Counts the presses of Stop: an answer settles only its own. */
  private presses = 0;
  private attempt = 0;
  private retryTimer: ReturnType<typeof setTimeout> | undefined;
  private graceTimer: ReturnType<typeof setTimeout> | undefined;
  private pollTimer: ReturnType<typeof setTimeout> | undefined;
  /** So many times in a row there was nothing new. */
  private quiet = 0;
  /** A stop that waits for a connection. */
  private held: HeldStop | null = null;
  private heldSince = 0;
  /** One from before the page was opened was looked for. */
  private resumed = false;
  /** It has been given a new id already. */
  private heldAnew = false;
  private heldTimer: ReturnType<typeof setTimeout> | undefined;
  private hiddenTimer: ReturnType<typeof setTimeout> | undefined;
  /** Hidden, and without a stream on purpose. */
  private resting = false;
  /** The stream that is open has brought everything up to now. */
  private live = false;
  /** What is on its way was asked about since the last break. */
  private checked = false;
  private busyTimer: ReturnType<typeof setTimeout> | undefined;
  private undoTimer: ReturnType<typeof setTimeout> | undefined;
  private backTimer: ReturnType<typeof setTimeout> | undefined;
  /** Entries known when the connection went away; `null` while it is fine. */
  private knownAtLoss: ReadonlySet<string> | null = null;
  private reloaded = false;
  private queued: ChatAction[] = [];
  private flushTimer: ReturnType<typeof setTimeout> | undefined;
  /** The question about a message that is under way; a newer one ends it. */
  private readonly asking = new Map<string, symbol>();
  private readonly watching = new Map<string, ReturnType<typeof setTimeout>>();
  private stopTimer: ReturnType<typeof setTimeout> | undefined;
  /** Ids the server has withdrawn for good: a new message may take their place. */
  private readonly withdrawn = new Set<string>();
  private readonly person: () => string | null;
  private readonly transport: Transport;

  constructor(chatId: string, transport: Transport, private readonly options: SessionOptions = {}) {
    const storage = options.storage !== undefined ? options.storage : typeof window === "undefined" ? null : window.localStorage;
    this.outboxStore = createOutbox(chatId, storage, options.userId ?? "", options.tab?.name);
    this.online = options.online ?? (() => typeof navigator === "undefined" || navigator.onLine);
    this.person = options.person ?? (() => options.userId ?? "");
    this.transport = this.guarded(transport);
    this.now = options.now ?? Date.now;
    this.newId = options.newId ?? (() => crypto.randomUUID());
    this.snap = {
      store: EMPTY,
      timeline: buildTimeline(EMPTY),
      loadFailed: null,
      loadingOlder: false,
      link: { kind: "ok" },
      rereading: false,
      away: null,
      // On its way when the page closed: nobody knows yet. And whoever sees
      // this page again may have signed in since.
      outbox: this.outboxStore.load().map((i) => (i.phase === "sending" ? { ...i, phase: "unconfirmed" } : i.reason === "signed_out" ? { ...i, reason: undefined } : i)),
      discarded: null,
      retrying: new Set(),
      resent: new Set(this.outboxStore.resent()),
      went: 0,
      kept: new Set(),
      stopping: null,
      stopOpen: null,
      stopHeld: null,
      answered: new Map(),
      told: { incomplete: this.outboxStore.told("incomplete"), plan: this.outboxStore.told("plan") },
      notice: null,
      busy: null,
      newChat: null,
    };
  }

  /** Is this still the page of the person it was opened for? */
  private mine(): boolean {
    const now = this.person();
    return this.outboxStore.valid() && (now === null || now === (this.options.userId ?? ""));
  }

  /** The token belongs to the device, not to this page: nothing of this page
   *  may go out in the name of somebody else. */
  private guarded(t: Transport): Transport {
    const check = <A extends unknown[], T>(fn: (...a: A) => Promise<T>) => (...a: A): Promise<T> => (this.mine() ? fn(...a) : Promise.reject(new Refused(401, "signed_out")));
    return {
      newest: check(() => t.newest()),
      older: check((before: string) => t.older(before)),
      changes: check((rev: number) => t.changes(rev)),
      stream: (rev, handlers) => t.stream(rev, handlers),
      send: check((m: Parameters<Transport["send"]>[0]) => t.send(m)),
      message: check((id: string) => t.message(id)),
      answer: check((...a: Parameters<Transport["answer"]>) => t.answer(...a)),
      works: check((id: string) => t.works(id)),
      again: check((id: string) => t.again(id)),
      retract: check((id: string) => t.retract(id)),
      dismiss: check((id: string) => t.dismiss(id)),
      cancel: check((stop: Stop) => t.cancel(stop)),
      setMode: check((mode: string) => t.setMode(mode)),
      setEffort: check((level: string) => t.setEffort(level)),
      openNow: check(() => t.openNow()),
      commands: check((signal: AbortSignal) => t.commands(signal)),
      files: check((query: string, signal: AbortSignal) => t.files(query, signal)),
      upload: check((file: File, signal: AbortSignal) => t.upload(file, signal)),
    };
  }

  /** Something about the sign-in changed in another tab. */
  readonly checkPerson = () => {
    if (!this.mine() || (this.options.userId && this.person() === null)) this.signedOut();
    else if (this.snap.link.kind === "signed_out") this.wake();
  };

  readonly getSnapshot = (): ChatSnapshot => this.snap;
  readonly subscribe = (fn: () => void): (() => void) => {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  };

  private set(patch: Partial<ChatSnapshot>) {
    this.snap = { ...this.snap, ...patch };
    for (const fn of this.listeners) fn();
  }

  /**
   * Frames come in bursts (a catch-up can be hundreds). They are taken in
   * together, once per picture: one timeline and one render, not one per
   * frame — React stops with "maximum update depth" otherwise.
   */
  /** Answers this device gave, until their entry says what it was answered with. */
  private readonly tried = new Map<string, Record<string, unknown>>();
  private awayTimer: ReturnType<typeof setTimeout> | undefined;
  /** The answer comes back with the state document, to every device. */
  private askAboutAccepted() {
    const left = () => (this.snap.store.state?.queue ?? []).flatMap((q) => (q.state === "accepted" && q.messageId ? [q.messageId] : []));
    if (this.awayTimer || !this.running || this.resting || !left().length) return;
    this.awayTimer = setTimeout(async () => {
      if (this.snap.link.kind === "ok" || this.snap.link.kind === "back") await Promise.all(left().map((id) => this.transport.message(id).catch(() => null)));
      this.awayTimer = undefined;
      this.askAboutAccepted();
    }, AWAY_ASK_MS);
  }

  private queue(action: ChatAction) {
    this.queued.push(action);
    this.flushTimer ??= setTimeout(this.flush, FRAME_MS);
  }
  private readonly flush = () => {
    clearTimeout(this.flushTimer);
    this.flushTimer = undefined;
    if (this.queued.length) this.apply(...this.queued.splice(0));
  };

  /**
   * Everything that changed since the held rev, by ordinary requests. True: the
   * loaded part is proved to be as the server has it now. False: there is more,
   * or it has to be loaded anew (`mustReload`). Throws when nobody answers.
   */
  private async catchUp(): Promise<boolean> {
    for (let i = 0; i < CHANGE_PAGES; i++) {
      const state = this.snap.store.state;
      const rev = this.snap.store.rev;
      const page = await this.transport.changes(rev);
      if (!this.running) return false;
      this.flush();
      if (page.reload || page.resetRev > this.snap.store.rev) {
        this.apply({ type: "reload" });
        return false;
      }
      this.apply(
        ...page.entries.map((entry): ChatAction => ({ type: "entry", entry })),
        { type: "caught_up", rev: page.rev },
        // One that came in meanwhile is newer than this one, also when both have the
        // same `rev`: the server does not raise it for every change.
        ...(page.state && this.snap.store.state === state ? [{ type: "state", state: page.state } as ChatAction] : []),
      );
      if (page.rev !== rev) this.quiet = 0;
      if (!page.hasMore) return true;
    }
    return false;
  }

  /** The stream speaks: it brings what is new by itself. */
  private streamLives = () => this.live && this.now() - this.heardAt < QUIET_MS;

  /** Something was done here: without a stream its outcome is asked for soon. */
  private ask() {
    this.quiet = 0;
    this.poll(POLL_SENT_MS);
  }

  /** A chat without a stream is slower, but never wrong. What has to be loaded
   *  anew is loaded by `connect`, with its pauses. */
  private poll(delay: number) {
    clearTimeout(this.pollTimer);
    // A request that was under way when the tab went to rest ends here.
    if (!this.running || this.resting) return;
    this.pollTimer = setTimeout(async () => {
      if (!this.streamLives() && this.snap.store.loaded && !this.snap.store.mustReload && this.snap.link.kind !== "signed_out" && this.snap.link.kind !== "changed") {
        try {
          if (await this.catchUp()) this.upToDate();
          else if (this.snap.store.mustReload) void this.connect();
        } catch (e) {
          if (this.isGone(e)) return;
          if (isSignedOut(e)) return this.signedOut();
          this.unreached();
        }
      }
      const busy = this.snap.timeline.working !== "no" || this.snap.outbox.some((i) => i.phase === "accepted");
      this.quiet = busy ? 0 : this.quiet + 1;
      this.poll(busy ? POLL_BUSY_MS : Math.min(POLL_MS * 2 ** (this.quiet - 1), POLL_MAX_MS));
    }, delay);
  }

  /** A new word about the stop of this work, not about one before it. */
  private saysOf(store: ChatStore, work: string): boolean {
    const turn = store.state?.lastStop?.turn;
    return lastStopOf(store) !== this.stopSeen && (!turn || work === "background" || work.split(" ").includes(turn));
  }

  private apply(...actions: ChatAction[]) {
    const store = actions.reduce(reduce, this.snap.store);
    if (store === this.snap.store) return;
    const timeline = buildTimeline(store, this.snap.timeline);
    const patch: Partial<ChatSnapshot> = { store, timeline };
    // Its entry is here: it arrived. A place in the queue proves less: the server
    // can still refuse it and take the place away. Only once it has said yes
    // (`accepted`) is that enough to let go of this copy.
    const arrived = this.snap.outbox.filter((i) => (isReturning(i) && i.phase !== "doubtful" ? false : hasEntry(store, i.messageId) || (i.phase === "accepted" && timeline.messageIds.has(i.messageId))));
    if (arrived.length) {
      for (const i of arrived) this.outboxStore.remove(i.messageId);
      patch.outbox = this.snap.outbox.filter((i) => !arrived.includes(i));
    }
    if (this.snap.kept.size) {
      const waits = new Set(store.state?.queue?.map((q) => q.messageId));
      const kept = [...this.snap.kept].filter((id) => waits.has(id));
      if (kept.length !== this.snap.kept.size) patch.kept = new Set(kept);
    }
    if (this.snap.stopOpen && (timeline.work !== this.snap.stopOpen || this.saysOf(store, this.snap.stopOpen))) {
      patch.stopOpen = null;
      // What was to be stopped is over: that is the answer.
      if (this.snap.notice?.code === "stop_unanswered") patch.notice = null;
    }
    if (this.snap.stopHeld && !this.held?.turn?.split(" ").some((id) => timeline.work?.split(" ").includes(id))) {
      this.held = null;
      this.outboxStore.holdStop(null);
      patch.stopHeld = null;
    }
    // Over when nothing of it works any more, or when a new word about a stop
    // came: it can also say that nobody could confirm it, once more.
    if (this.snap.stopping && (timeline.work !== this.snap.stopping || this.saysOf(store, this.snap.stopping))) {
      clearTimeout(this.stopTimer);
      patch.stopping = null;
    }
    for (const [key, content] of this.tried) {
      const e = [...store.entries.values()].find((x) => x.key === key)?.event;
      if (e?.kind !== "request" || e.status === "open") continue;
      this.tried.delete(key);
      if (e.status !== "answered" || !sameAnswer(e.answer, content)) continue;
      patch.answered = new Map([...(patch.answered ?? this.snap.answered), [key, content]]);
      if (this.snap.notice?.of === key) patch.notice = null;
    }
    this.set(patch);
    this.askAboutAccepted();
  }

  // ── connection ────────────────────────────────────────────────────────────

  start() {
    if (this.running) return;
    this.running = true;
    this.resumed = false;
    void this.connect();
  }

  stop() {
    this.flush();
    this.running = false;
    this.generation++;
    this.closeStream?.();
    this.closeStream = null;
    clearTimeout(this.awayTimer);
    this.awayTimer = undefined;
    clearTimeout(this.pollTimer);
    clearTimeout(this.hiddenTimer);
    this.resting = false;
    clearTimeout(this.retryTimer);
    this.noGrace();
    clearTimeout(this.undoTimer);
    clearTimeout(this.backTimer);
    clearTimeout(this.stopTimer);
    clearTimeout(this.heldTimer);
    clearTimeout(this.busyTimer);
    for (const id of this.watching.values()) clearTimeout(id);
    this.watching.clear();
    this.asking.clear();
  }

  /** The device came back (network, foreground): do not wait for a timer. A
   *  stream that was silent for longer than the server's pings died unnoticed. */
  readonly wake = () => {
    // The network is back: a stop that waits for it goes first.
    if (this.held) void this.sendHeld();
    if (!this.running || this.resting || (this.closeStream && this.now() - this.heardAt < QUIET_MS)) return;
    if (this.closeStream) this.dropped();
    this.attempt = 1;
    void this.connect();
  };

  /** The tab is looked at, or not any more. What it had stays on the screen: it
   *  is there at once, and what was missed comes with one request. */
  readonly seen = (visible: boolean): void => {
    clearTimeout(this.hiddenTimer);
    if (!this.running) return;
    if (!visible) this.hiddenTimer = setTimeout(this.rest, HIDDEN_MS);
    else if (this.resting) {
      this.resting = false;
      this.attempt = 1;
      this.reread();
      void this.connect();
      this.watchBusy();
    } else {
      // A phone that slept did not even get to rest.
      if (this.now() - this.heardAt >= QUIET_MS) this.reread();
      this.wake();
    }
  };

  /** What it shows is from before: it is not said as if it were now. */
  private reread() {
    const { store, link, rereading } = this.snap;
    if (!rereading && store.loaded && (link.kind === "ok" || link.kind === "back")) this.set({ rereading: true });
  }

  private readAgain() {
    if (this.snap.rereading) this.set({ rereading: false });
  }

  /** Nothing of this tab is open: unsent, on its way, or waiting for a word. */
  private isSettled(): boolean {
    const { outbox, stopping, retrying, link, store, discarded } = this.snap;
    const draft = this.outboxStore.draft();
    return store.loaded && link.kind === "ok" && !outbox.length && !stopping && !this.held && !retrying.size && !discarded && !this.tried.size && !draft.text.trim() && !draft.files.length && !draft.quotes?.length;
  }

  private readonly rest = () => {
    if (!this.running) return;
    if (!this.isSettled()) {
      this.hiddenTimer = setTimeout(this.rest, HIDDEN_AGAIN_MS);
      return;
    }
    this.flush();
    this.resting = true;
    this.generation++;
    this.closeStream?.();
    this.closeStream = null;
    this.live = false;
    for (const timer of [this.pollTimer, this.retryTimer, this.awayTimer, this.busyTimer]) clearTimeout(timer);
    this.awayTimer = undefined;
    this.noGrace();
  };

  /** The device says it has no network: no need to wait for a timeout. */
  readonly sleep = () => {
    if (this.running && this.closeStream) this.dropped();
  };

  private async connect() {
    this.flush();
    if (!this.running || this.resting) return;
    const generation = ++this.generation;
    clearTimeout(this.retryTimer);
    this.closeStream?.();
    this.closeStream = null;
    this.live = false;
    if (this.snap.store.loaded && !this.snap.store.mustReload && this.attempt > 0) {
      // After a break: was it the connection, or is the chat gone by now? What
      // was missed comes with the answer.
      try {
        if (await this.catchUp() && generation === this.generation) this.upToDate();
      } catch (e) {
        if (generation !== this.generation || this.isGone(e)) return;
        if (isSignedOut(e)) return this.signedOut();
        return this.dropped();
      }
      if (generation !== this.generation) return;
    }
    if (!this.snap.store.loaded || this.snap.store.mustReload) {
      const reload = this.snap.store.loaded;
      try {
        const page = await this.transport.newest();
        if (generation !== this.generation) return;
        if (reload) this.reloaded = true;
        this.apply({ type: "newest", page });
        this.set({ loadFailed: null });
        void this.completeTurn();
      } catch (e) {
        if (generation !== this.generation) return;
        if (this.isGone(e)) return;
        if (isSignedOut(e)) return this.signedOut();
        this.set({ loadFailed: reasonOf(e) });
        return this.dropped();
      }
    }
    this.heardAt = this.now();
    this.closeStream = this.transport.stream(this.snap.store.rev, {
      onFrame: (frame) => generation === this.generation && this.onFrame(frame),
      onClosed: () => generation === this.generation && this.dropped(),
    });
    this.poll(POLL_FIRST_MS);
  }

  /** Asking again cannot help: only signing in does. Coming back to the page
   *  (`wake`) tries once more, in case it happened in another tab. */
  private signedOut() {
    const now = this.person();
    const link: Link = this.mine() || now === null ? { kind: "signed_out", ...(this.outboxStore.valid() ? {} : { forgotten: true }) } : { kind: "changed", other: now !== (this.options.userId ?? "") };
    if (!this.running || this.snap.link.kind === link.kind) return;
    this.flush();
    this.generation++;
    this.closeStream?.();
    this.closeStream = null;
    clearTimeout(this.retryTimer);
    clearTimeout(this.pollTimer);
    this.noGrace();
    clearTimeout(this.backTimer);
    this.knownAtLoss ??= this.snap.store.loaded ? new Set(this.snap.store.entries.keys()) : null;
    this.set({ link, away: null, rereading: false, ...(this.snap.store.loaded ? {} : { loadFailed: "signed_out" }) });
  }

  /** The server took or refused something for another reason: signed in again. */
  private signedIn() {
    if (this.snap.link.kind === "signed_out") this.wake();
  }

  private isGone(e: unknown): boolean {
    if (!(e instanceof Refused && e.reason === "chat_gone")) return false;
    this.apply({ type: "gone" });
    this.stop();
    return true;
  }

  private onFrame(frame: StreamFrame) {
    this.heardAt = this.now();
    if (frame.type === "ping") return;
    this.queue(frame);
    if (frame.type === "entry" || frame.type === "live" || frame.type === "state") return;
    this.flush();
    if (frame.type === "gone") this.stop();
    else if (frame.type === "reload") void this.connect();
    else if (frame.type === "caught_up") this.caughtUp();
  }

  private dropped() {
    this.flush();
    this.generation++;
    this.closeStream?.();
    this.closeStream = null;
    this.live = false;
    if (!this.running) return;
    this.unreached();
    // Was it only the stream? A request tells, and brings what is new.
    this.poll(0);
    const delay = Math.min(RETRY_BASE_MS * 2 ** this.attempt++, RETRY_MAX_MS);
    this.retryTimer = setTimeout(() => void this.connect(), delay);
  }

  private noGrace() {
    clearTimeout(this.graceTimer);
    this.graceTimer = undefined;
  }

  /** Neither stream nor request came through. For a moment that is nothing. */
  private unreached() {
    if (!this.snap.store.loaded || this.graceTimer || this.snap.link.kind === "lost" || this.snap.link.kind === "signed_out" || this.snap.link.kind === "changed") return;
    this.knownAtLoss ??= new Set(this.snap.store.entries.keys());
    clearTimeout(this.backTimer);
    const since = this.now();
    this.graceTimer = setTimeout(() => {
      this.graceTimer = undefined;
      this.set({ link: { kind: "lost", since }, away: null, rereading: false });
    }, LOST_GRACE_MS);
  }

  private caughtUp() {
    this.attempt = 0;
    this.live = true;
    this.checked = false;
    this.upToDate();
  }

  /** The only place that may say "nothing missed" (§7.4): the stream, or a
   *  request, has brought everything up to now. */
  private upToDate() {
    this.noGrace();
    this.readAgain();
    const known = this.knownAtLoss;
    this.knownAtLoss = null;
    if (known && (this.snap.link.kind === "lost" || this.snap.link.kind === "signed_out")) {
      const reloaded = this.reloaded;
      const fresh = reloaded ? [] : visibleEntries(this.snap.store).filter((e) => !known.has(e.id) && isReadable(e));
      const away = fresh.length ? { count: fresh.length, firstKey: fresh[0].key } : null;
      this.set({ link: { kind: "back", reloaded }, away });
      // Nothing to look at: the word goes by itself.
      if (!away && !reloaded) this.backTimer = setTimeout(this.dismissLink, BACK_MS);
    }
    else if (this.snap.link.kind === "signed_out") this.set({ link: { kind: "ok" } });
    this.reloaded = false;
    this.resumeStop();
    // Somebody answered: now it gets through, no need to wait for its timer.
    if (this.held) void this.sendHeld();
    // Once after a break: a request every few seconds has nothing new to ask.
    if (this.checked && !known) return;
    this.checked = true;
    for (const i of this.snap.outbox) {
      // Signed in again: it can go out now.
      if (i.reason === "signed_out") this.setItem(i.messageId, { reason: undefined });
      if (i.phase === "unconfirmed") void this.clarify(i.messageId);
      else if (i.phase === "returning" || i.phase === "unreturned") this.returnAgain(i.messageId);
      // Accepted long ago and still no entry: on an older page, or nobody has it.
      else if (i.phase === "accepted") this.watch(i.messageId, this.now() - i.createdAt > ACCEPTED_KEPT_MS ? 0 : ACCEPTED_KEPT_MS);
    }
  }

  readonly dismissLink = () => {
    clearTimeout(this.backTimer);
    if (this.snap.link.kind === "back") this.set({ link: { kind: "ok" }, away: null });
  };

  // ── history ───────────────────────────────────────────────────────────────

  readonly loadOlder = async (): Promise<void> => {
    const { store, loadingOlder } = this.snap;
    if (!store.from || loadingOlder) return;
    const first = visibleEntries(store)[0];
    if (!first) return;
    this.set({ loadingOlder: true });
    try {
      const page = await this.transport.older(first.id);
      if (!this.running) return;
      // Drawn a piece at a time, the newest first: all at once would block the
      // finger that scrolls there.
      let at = store.from;
      for (let end = page.entries.length; end >= 0; end -= DRAWN_AT_ONCE) {
        const start = Math.max(0, end - DRAWN_AT_ONCE);
        // A reload in between has replaced the part this page belongs to.
        if (!this.snap.store.from || comparePosition(this.snap.store.from, at) !== 0) break;
        this.apply({ type: "older", page: { ...page, entries: page.entries.slice(start, end), hasMore: start > 0 || page.hasMore } });
        if (!start || !this.snap.store.from) break;
        at = this.snap.store.from;
        await drawn();
        // Nobody looks at this chat any more.
        if (!this.running) return;
      }
      if (this.snap.store.mustReload) void this.connect();
    } catch (e) {
      this.notify(reasonOf(e));
    } finally {
      this.set({ loadingOlder: false });
    }
  };

  /** The page begins inside a turn: its header is on an older page. */
  private async completeTurn() {
    for (let i = 0; i < 20 && this.snap.timeline.cut && this.running; i++) {
      const before = this.snap.store.from;
      await this.loadOlder();
      if (this.snap.store.from === before) return;
    }
  }

  // ── sending ───────────────────────────────────────────────────────────────

  private setItem(messageId: string, patch: Partial<OutboxItem>) {
    const outbox = this.snap.outbox.map((i) => (i.messageId === messageId ? { ...i, ...patch } : i));
    const item = outbox.find((i) => i.messageId === messageId);
    if (!item) return;
    this.outboxStore.save(item);
    this.set({ outbox });
  }

  /** The server has said yes. Does it stand in the chat already, this device
   *  needs no copy of its own any more. */
  private accepted(messageId: string) {
    this.setItem(messageId, { phase: "accepted", reason: undefined, unsure: false });
    if (this.snap.timeline.messageIds.has(messageId)) return this.forget(messageId);
    this.watch(messageId, ACCEPTED_KEPT_MS);
  }

  /** Leaves this device: it arrived, or it is in the field again. */
  private forget(messageId: string) {
    clearTimeout(this.watching.get(messageId));
    this.watching.delete(messageId);
    this.asking.delete(messageId);
    this.outboxStore.remove(messageId);
    this.set({ outbox: this.snap.outbox.filter((i) => i.messageId !== messageId) });
  }

  private readonly itemOf = (messageId: string) => this.snap.outbox.find((i) => i.messageId === messageId);

  /** Takes the only right to ask about a message; `false` = it was replaced. */
  private claim(messageId: string): () => boolean {
    const token = Symbol(messageId);
    this.asking.set(messageId, token);
    return () => this.running && this.asking.get(messageId) === token;
  }

  readonly send = (text: string, attachments: SentAttachment[] = []): void => {
    const after = this.end();
    const item: OutboxItem = { messageId: this.newId(), text, attachments, after, createdAt: this.now(), triedAt: this.now(), phase: "sending" };
    this.outboxStore.save(item);
    this.outboxStore.wrote(item.messageId);
    this.set({ outbox: [...this.snap.outbox, item], went: this.snap.went + 1 });
    void this.post(item);
    // Whoever writes on has seen what came in meanwhile.
    this.dismissLink();
  };

  private async post(item: OutboxItem) {
    const id = item.messageId;
    // Without a network nothing leaves the device: certain, no need to ask.
    if (!this.online()) return this.setItem(id, item.unsure ? { phase: "unconfirmed" } : { phase: "failed", reason: "no_connection", unsent: true });
    try {
      const { newChat } = await this.transport.send({ messageId: id, text: item.text, attachments: item.attachments });
      this.signedIn();
      this.dismissBusy();
      if (newChat) {
        this.forget(id);
        return this.set({ newChat: newChat.id });
      }
      if (this.itemOf(id)?.phase !== "sending" && this.itemOf(id)?.phase !== "unconfirmed") return;
      this.accepted(id);
      this.ask();
    } catch (e) {
      if (isSignedOut(e)) this.signedOut();
      else if (e instanceof Refused) this.signedIn();
      // It is being taken back meanwhile: whatever became of this request.
      if (this.itemOf(id)?.phase !== "sending" && this.itemOf(id)?.phase !== "unconfirmed") return;
      if (e instanceof Refused) {
        if (e.busy) this.noPlace(e.busy);
        // This attempt was refused. An earlier one may have arrived all the
        // same; that a message was withdrawn is certain for every attempt.
        if (!item.unsure || e.reason === "message_withdrawn") return this.setItem(id, { phase: "failed", reason: e.reason, unsure: false });
        this.setItem(id, { phase: "unconfirmed" });
        return this.clarify(id);
      }
      this.setItem(id, { unsure: true });
      setTimeout(() => this.itemOf(id)?.phase === "sending" && this.setItem(id, { phase: "unconfirmed" }), UNCONFIRMED_AFTER_MS);
      await this.clarify(id);
    }
  }

  /** Asks the server whether it has the message; sends nothing. Only "I do not
   *  know it" makes it "not sent": a refused question leaves it open. */
  private async clarify(messageId: string) {
    const current = this.claim(messageId);
    const item = this.itemOf(messageId);
    if (!item) return;
    // Sent by a page that is gone: its request may still be on the way.
    const late = item.triedAt && item.phase === "unconfirmed" && !item.unsure ? item.triedAt + LATE_MS : 0;
    for (let tries = 0; current() && tries < ASK_TRIES; tries++) {
      try {
        const known = await this.transport.message(messageId);
        if (!current()) return;
        if (known || this.now() >= late) return void (await this.settle(messageId, known));
      } catch (e) {
        if (!current()) return;
        if (e instanceof Refused) this.setItem(messageId, { phase: "unconfirmed", unsure: true });
        if (isSignedOut(e)) return this.signedOut();
      }
      await new Promise((resolve) => setTimeout(resolve, askDelay(tries)));
    }
    if (current()) this.setItem(messageId, { phase: "unconfirmed", unsure: true });
  }

  /** The server has said what it knows of a message. */
  private async settle(messageId: string, known: { delivery: { state: string } | null; newChat?: { id: string } } | null) {
    this.asking.delete(messageId);
    const item = this.itemOf(messageId);
    if (!item) return;
    if (!known) return this.setItem(messageId, { phase: "failed", reason: "no_connection", unsure: false });
    if (known.delivery?.state === "withdrawn") return this.setItem(messageId, { phase: "failed", reason: "message_withdrawn", unsure: false });
    if (known.delivery?.state === "dismissed") return this.forget(messageId);
    if (known.newChat) {
      this.forget(messageId);
      return this.set({ newChat: known.newChat.id });
    }
    this.accepted(messageId);
    if (known.delivery?.state !== "ended") return;
    // Its turn is over, so its entry is there. Only what was seen lets this copy
    // go, or the proof that the loaded part is complete without it: then it
    // stands on an older page.
    const complete = await this.catchUp().catch(() => false);
    if (this.snap.store.mustReload) void this.connect();
    else if (complete && this.snap.store.from && this.itemOf(messageId)?.phase === "accepted" && this.now() - item.createdAt > ACCEPTED_KEPT_MS) this.forget(messageId);
  }

  /** An accepted message shows up as an entry or in the queue. If it does not,
   *  the server is asked, less and less often; in the end nobody knows. */
  private watch(messageId: string, delay: number, asked = 0) {
    if (!this.running) return;
    clearTimeout(this.watching.get(messageId));
    this.watching.set(messageId, setTimeout(async () => {
      this.watching.delete(messageId);
      if (this.itemOf(messageId)?.phase !== "accepted") return;
      if (asked >= ACCEPTED_ASKED) return this.setItem(messageId, { phase: "unconfirmed", unsure: true });
      const current = this.claim(messageId);
      let known: Awaited<ReturnType<Transport["message"]>> | undefined;
      try {
        known = await this.transport.message(messageId);
      } catch (e) {
        if (isSignedOut(e) && current()) return this.signedOut();
      }
      if (!current()) return;
      if (known !== undefined) await this.settle(messageId, known);
      if (this.itemOf(messageId)?.phase === "accepted") this.watch(messageId, ACCEPTED_KEPT_MS * 2 ** (asked + 1), asked + 1);
    }, delay));
  }

  /** "Try again" for a message that is still on this device. Same id. */
  readonly retryLocal = (messageId: string): void => {
    const item = this.snap.outbox.find((i) => i.messageId === messageId);
    if (!item || (item.phase !== "failed" && item.phase !== "unconfirmed")) return;
    this.asking.delete(messageId);
    // Sent again it stands at the end, where it will also be in the record.
    this.keep({ ...item, phase: "sending", reason: undefined, triedAt: this.now(), unsent: false, after: this.end(), createdAt: this.now() });
    this.sentHere();
    void this.post(item);
  };

  /** Something of the operator's went out here: the view goes to the end. */
  readonly sentHere = (): void => this.set({ went: this.snap.went + 1 });

  readonly discard = (messageId: string): void => {
    const item = this.itemOf(messageId);
    // Unconfirmed: it may have arrived, so there is nothing to promise yet.
    if (!item || !["failed", "part", "found"].includes(item.phase)) return;
    this.forget(messageId);
    this.toBin(item);
    if (item.phase === "failed") void this.withdraw(item);
  };

  private toBin(item: OutboxItem) {
    clearTimeout(this.undoTimer);
    this.undoTimer = setTimeout(() => this.set({ discarded: null }), UNDO_MS);
    this.set({ discarded: item });
  }

  /** Back as a new message, once it is certain that the old one never runs. */
  readonly undoDiscard = (): void => {
    const old = this.snap.discarded;
    if (!old) return;
    clearTimeout(this.undoTimer);
    this.set({ discarded: null });
    if (old.phase === "part" || old.phase === "found") return this.keep(old);
    if (old.unsent || this.withdrawn.has(old.messageId)) return this.asNew(old);
    this.keep({ ...old, phase: "returning", to: "chat" });
    void this.bringBack(old.messageId);
  };

  /** The old id is withdrawn for good; the words go on under a new one. */
  private asNew(old: OutboxItem) {
    this.forget(old.messageId);
    this.keep({ ...old, messageId: this.newId(), phase: "failed", to: undefined, unsure: false });
  }

  /** Puts a failed message, or the rest of one, into the field to change it. */
  readonly edit = (messageId: string): void => {
    const item = this.itemOf(messageId);
    if (!item || !["failed", "part", "doubtful", "found"].includes(item.phase)) return;
    // Files the server does not know any more, or this agent cannot take, cannot go out again.
    this.setItem(messageId, { phase: "returned", to: "field", batch: undefined, ...(DROPS_FILES.has(item.reason ?? "") ? { attachments: [] } : {}) });
    if (item.phase === "failed") void this.withdraw(item);
  };

  /** Nothing of this id may arrive any more, also not a late request. */
  private async withdraw({ messageId, unsent }: OutboxItem) {
    for (let tries = 0; !unsent && tries < RETURN_TRIES && this.running; tries++) {
      try {
        await this.transport.retract(messageId);
        this.withdrawn.add(messageId);
        return;
      } catch (e) {
        if (e instanceof Refused) {
          if (e.reason !== "already_running") return;
          // It had arrived after all: there is nothing left to bring back.
          if (this.snap.discarded?.messageId === messageId) this.set({ discarded: null });
          return this.notify("already_arrived");
        }
      }
      await new Promise((resolve) => setTimeout(resolve, askDelay(tries)));
    }
  }

  /** "Try again" at a message of the chat. After an empty answer its turn is
   *  done: that is a new message with the same words. */
  readonly tryAgain = (item: MessageItem): void => {
    if (item.status.kind !== "empty" && isNamed(item.messageId)) return void this.retrySent(item);
    // Its words go out as a new message, with an id of its own: the server cannot
    // tell a second one from it, so once is enough, over a reload too.
    if (this.snap.resent.has(item.key)) return;
    this.outboxStore.sentAgain(item.key);
    this.set({ resent: new Set(this.snap.resent).add(item.key) });
    this.send(item.text, item.attachments);
  };

  /** "Try again" for a message the server has: lost on the way to the agent, or
   *  its turn broke. By its id alone: the server has the whole text, this device
   *  may only have a preview. After an empty
   *  answer the turn is done: that is a new message (`send`). */
  readonly retrySent = async (item: MessageItem): Promise<void> => {
    const id = item.messageId;
    if (!id || this.snap.retrying.has(id)) return;
    this.set({ retrying: new Set(this.snap.retrying).add(id), went: this.snap.went + 1 });
    try {
      const { duplicate } = await this.transport.again(id);
      this.ask();
      this.dismissBusy();
      if (duplicate) this.notify("already_arrived");
    } catch (e) {
      this.failed(e);
    } finally {
      const retrying = new Set(this.snap.retrying);
      retrying.delete(id);
      this.set({ retrying });
    }
  };

  /**
   * Takes a message back that the agent does not have yet. From here on this
   * device keeps it until the server has given back the full text, over a
   * reload too: an answer that got lost loses no word.
   */
  readonly retract = async (messageId: string, to: "field" | "bin" = "field"): Promise<void> => {
    const { items } = this.snap.timeline;
    const other = items.flatMap((i) => waitingOf(i) ?? []).find((w) => w.messageId === messageId);
    const shown = other ? { ...other, attachments: [] } : items.find((i): i is MessageItem => i.type === "message" && i.messageId === messageId);
    if (!shown || (this.itemOf(messageId) && this.itemOf(messageId)?.phase !== "unreturned")) return;
    this.takeBack({ messageId, text: shown.text, cut: shown.cut, attachments: shown.attachments, from: other?.from }, { to });
    await this.bringBack(messageId);
  };

  /** From here on this device holds the message, whatever the server says. */
  private takeBack(m: Waiting, more: Partial<OutboxItem>) {
    this.keep({ ...m, after: this.end(), createdAt: this.now(), phase: "returning", ...more });
  }

  private keep(item: OutboxItem) {
    this.outboxStore.save(item);
    const outbox = [...this.snap.outbox.filter((i) => i.messageId !== item.messageId), item];
    this.set({ outbox: outbox.sort((a, b) => a.createdAt - b.createdAt) });
  }
  private end(): Position | null {
    const last = visibleEntries(this.snap.store).at(-1);
    return last ? { ts: last.ts, seq: last.seq } : null;
  }

  /** Asks once more for a message nobody gave back. */
  readonly returnAgain = (messageId: string): void => {
    this.setItem(messageId, { phase: "returning", reason: undefined });
    void this.bringBack(messageId);
  };

  /** "I have seen it": the message whose outcome nobody knows goes. */
  readonly dismiss = async (messageId: string): Promise<void> => {
    try {
      await this.transport.dismiss(messageId);
      this.forget(messageId);
    } catch (e) {
      if (isSignedOut(e)) this.signedOut();
      const reason = reasonOf(e);
      // By now somebody can tell: its turn began, or it can be taken back.
      if (reason === "already_running" || reason === "message_unknown") this.forget(messageId);
      else if (reason === "unsupported") this.returnAgain(messageId);
      else this.notify(reason);
    }
  };

  /** The first try is waited for, further ones go on by themselves. */
  private async bringBack(messageId: string, tries = 0): Promise<void> {
    const current = this.claim(messageId);
    try {
      const back = await this.transport.retract(messageId);
      if (current()) this.cameBack(messageId, back);
    } catch (e) {
      const item = this.itemOf(messageId);
      if (!current() || !item) return;
      if (isSignedOut(e)) return this.signedOut();
      if (e instanceof Refused && e.status !== 429) {
        if (e.reason === "already_running") {
          this.forget(messageId);
          // Stopping, it was one that had just begun: that is no news.
          return item.batch ? undefined : this.notify("already_arrived");
        }
        if (e.reason === "outcome_unknown" && item.to !== "chat")
          return this.setItem(messageId, { phase: "doubtful", text: e.beside.text || item.text, cut: e.beside.text ? !!e.beside.chars : !!item.cut, unshown: !e.beside.text && !!item.cut, attachments: e.beside.attachments?.length ? e.beside.attachments : item.attachments, from: whoseIs(e.beside, item.from) });
        return this.notReturned(item, e.reason);
      }
      if (tries >= RETURN_TRIES) return this.notReturned(item, reasonOf(e));
      setTimeout(() => current() && void this.bringBack(messageId, tries + 1), askDelay(tries));
    }
  }

  private notReturned(item: OutboxItem, reason: string) {
    // One that was thrown away and wanted back: it may have arrived.
    this.setItem(item.messageId, item.to === "chat" ? { phase: "unconfirmed", unsure: true, to: undefined } : { phase: "unreturned", reason });
  }

  private cameBack(messageId: string, back: Withdrawn | undefined) {
    const item = this.itemOf(messageId);
    if (!item) return;
    this.withdrawn.add(messageId);
    if (item.to === "chat") return this.asNew(item);
    if (item.twin) return this.forget(messageId);
    const whole: OutboxItem = { ...item, text: back?.text || item.text, attachments: back?.attachments?.length ? back.attachments : item.attachments, cut: back?.text ? !!back.chars : item.cut, phase: "returned", from: whoseIs(back, item.from) };
    if (item.to === "bin") {
      this.forget(messageId);
      return this.toBin(whole.cut ? { ...whole, phase: "part" } : whole);
    }
    // The server had no words, and here is only their beginning: that is said,
    // it does not pass for the whole.
    this.setItem(messageId, whole.from ? { ...whole, phase: "found" } : whole.cut ? { ...whole, phase: "part" } : whole);
  }

  /** The field has it now. */
  readonly taken = (messageId: string): void => this.forget(messageId);

  // ── the other commands ────────────────────────────────────────────────────

  /**
   * Stops everything of this chat that works, a helper without a turn too.
   * First of all the stop; then every message that waited is accounted for:
   * the answer brings it back, or names it as kept, or it is asked for by its
   * id. The answer alone cannot be trusted with that: a browser repeats a
   * request whose connection broke, and only the first one gets the texts.
   */
  readonly cancel = async (): Promise<void> => {
    const { work, items } = this.snap.timeline;
    if (!work || this.snap.stopping === work || this.snap.stopHeld) return;
    this.stopSeen = lastStopOf(this.snap.store);
    const press = ++this.presses;
    /** Another turn can have been stopped since: then this one only brings its words. */
    const current = () => press === this.presses;
    this.set({ stopping: work });
    clearTimeout(this.stopTimer);
    this.stopTimer = setTimeout(() => {
      this.stopUnanswered();
    }, STOP_PATIENCE_MS);
    const waits = new Set(["queued", "accepted", "starting"]);
    const own = new Set(this.outboxStore.written());
    let waiting: Waiting[] = [
      // In the order of the queue, and only what was written on this device. The
      // rest stays in the chat as not sent, for whoever wrote it.
      ...items.flatMap((i): Waiting[] =>
        i.type === "message" && i.messageId && own.has(i.messageId) && waits.has(i.status.kind) ? [{ messageId: i.messageId, text: i.text, cut: i.cut, attachments: i.attachments }] : []),
      // Also one still on its way: it was there when the stop was pressed.
      ...this.snap.outbox.filter((i) => ["accepted", "sending", "unconfirmed"].includes(i.phase)),
    ];
    // It can stand in the queue already while its request is still under way.
    waiting = waiting.filter((m, n) => waiting.findIndex((x) => x.messageId === m.messageId) === n);
    /** Of this tap: names the stop, and what comes back with it. */
    const batch = this.newId();
    const now = this.now();
    const order = waiting.map((m) => m.messageId);
    const place = (id: string) => now + order.indexOf(id);
    const hold = (m: Waiting, more: Partial<OutboxItem> = {}) => this.takeBack({ messageId: m.messageId, text: m.text, cut: m.cut, attachments: m.attachments, from: m.from }, { to: "field", batch, createdAt: place(m.messageId), ...more });
    // This device holds what waits before the stop leaves it, over a reload too:
    // from then on nobody else may have the words.
    const mine = new Map(this.snap.outbox.map((i) => [i.messageId, i]));
    for (const m of waiting) hold(m);
    const letGo = (id: string) => {
      if (this.itemOf(id)?.batch !== batch) return;
      this.forget(id);
      const before = mine.get(id);
      if (before) this.keep(before);
    };
    let answer: Awaited<ReturnType<Transport["cancel"]>>;
    let unanswered = false;
    /** The lists were taken. Else it has stopped, and what waits is held. */
    let listed = true;
    const queued = (this.snap.store.state?.queue ?? []).flatMap((q) => (q.messageId && waits.has(q.state) ? [q.messageId] : []));
    const seen = items.flatMap((i) => [waits.has(waitingOf(i)?.state ?? "") ? waitingOf(i)?.messageId : null, ...(i.type === "message" && waits.has(i.status.kind) ? [i.messageId] : [])]).filter((id): id is string => !!id);
    const others = [...new Set([...queued, ...seen])].filter((id) => !order.includes(id));
    // Of several turns the one with a message: its stop ends the agent's own as well.
    const turns = work === "background" ? [] : work.split(" ");
    const turn = turns.findLast((id) => items.some((i) => i.type === "turn" && i.turnId === id && i.turn?.trigger === "message")) ?? turns.at(-1);
    const stop: Stop = { stopId: batch, own: order, others, ...(turn ? { turn } : {}) };
    // From the press on: a reload before its answer must not lose it.
    if (turn) this.outboxStore.holdStop({ ...stop, turn });
    /** What an attempt without an outcome had in its hand. */
    const beside: Required<Pick<Stopped, "withdrawn" | "kept">> = { withdrawn: [], kept: [] };
    const note = (e: unknown) => {
      if (!(e instanceof Unreachable)) return;
      beside.withdrawn.push(...(e.beside.withdrawn ?? []));
      beside.kept.push(...(e.beside.kept ?? []));
    };
    try {
      for (let next: Stop | null = stop; next; ) {
        const asked: Stop = next;
        next = null;
        try {
          answer = await this.transport.cancel(asked);
          listed = !!asked.own;
        } catch (e) {
          if (e instanceof Refused) {
            next = this.simpler(asked, e, work, now);
            if (!next) throw e;
          } else {
            if (unanswered) throw e;
            // No answer: the same stop is asked for once more. It brings back also
            // what has no id.
            unanswered = true;
            note(e);
            next = asked;
          }
        }
      }
    } catch (e) {
      note(e);
      // "Nothing runs" is what was asked for: the end is on its way.
      const fine = e instanceof Refused && ["nothing_running", "turn_over"].includes(e.reason);
      if (current()) {
        clearTimeout(this.stopTimer);
        this.set({ stopping: null });
      }
      if (isSignedOut(e)) this.signedOut();
      if (e instanceof Refused && !fine) {
        // Whatever it says, it says it of this attempt. One before it may have
        // been carried out: ours without an answer, or one the browser repeated
        // by itself, of which this page never hears. So the server is asked for
        // every message: what still waits stays there, the rest is brought back.
        const stays = await Promise.all(waiting.map((m) => this.transport.message(m.messageId).then((k) => !!k && !["withdrawn", "dismissed"].includes(k.delivery?.state ?? "queued"), () => false)));
        const left = waiting.filter((_, n) => stays[n]);
        for (const m of left) letGo(m.messageId);
        waiting = waiting.filter((_, n) => !stays[n]);
        if (!current()) {
          // Its turn is over, whatever became of it.
        } else if (unanswered || waiting.length || e.reason === "unsupported") this.stopUnanswered();
        else if (!isSignedOut(e)) this.notify(e.reason);
      } else if (!current()) {
        // The words it held are asked for below.
      } else if (!fine && turn && e instanceof Unreachable && !e.said.reason) {
        // It did not get through, or its answer did not. It is asked for again
        // when somebody answers: the same stop, and only for this turn.
        this.heldAnew = false;
        this.hold({ ...stop, turn }, this.now());
      } else if (!fine) this.stopUnanswered();
    }
    if (current() && !this.held) this.outboxStore.holdStop(null);
    if (current() && answer) this.set({ stopOpen: null });
    // The second attempt can bring the same ones again.
    const withdrawn = [...(answer?.withdrawn ?? [])];
    for (const m of beside.withdrawn) if (!withdrawn.some((w) => w.messageId === m.messageId && (m.messageId || w.text === m.text))) withdrawn.push(m);
    const kept = [...new Set([...(answer?.kept ?? []), ...beside.kept])];
    if (kept.length) {
      kept.forEach(letGo);
      this.set({ kept: new Set([...this.snap.kept, ...kept]) });
      this.notify("kept");
    }
    if (!listed) {
      waiting.forEach((m) => letGo(m.messageId));
      if (waiting.length || others.length) this.notify("stopped_rest_waits");
      waiting = [];
    }
    if (current()) this.nothingStopped(answer);
    // In the order they were sent; one without an id came from the other view.
    const after = this.end();
    const isText = (m: Pick<Waiting, "text" | "cut">, text: string) => (m.cut ? text.startsWith(m.text) : text === m.text);
    const nameless = items.flatMap((i) => waitingOf(i) ?? []).filter((w) => !w.messageId);
    /** Whose text came back: `undefined` = the operator's. What nothing here
     *  says to be theirs is not taken for it; sent from the field it would go
     *  out in their name. */
    const whose = (m: Withdrawn): OutboxItem["from"] => {
      if (m.origin) return whoseIs(m, undefined);
      if (m.messageId && own.has(m.messageId)) return undefined;
      // By its words alone only where the server says nothing at all of whose they are.
      const known = m.messageId ? waiting.find((w) => w.messageId === m.messageId) : m.origin === undefined ? waiting.find((w) => !w.from && isText(w, m.text ?? "")) : undefined;
      return known ? known.from : (nameless.find((n) => isText(n, m.text ?? ""))?.from ?? "other");
    };
    let last = now + waiting.length;
    for (const m of withdrawn) {
      // A stop can be faster than the message: then the server has no words of it,
      // and the ones here are all there are.
      const here = m.messageId ? waiting.find((w) => w.messageId === m.messageId) : undefined;
      const text = m.text || here?.text || "";
      const cut = m.text ? !!m.chars : !!here?.cut;
      this.keep({ messageId: m.messageId ?? this.newId(), text, cut, attachments: m.attachments?.length ? m.attachments : (here?.attachments ?? []), after, createdAt: m.messageId && order.includes(m.messageId) ? place(m.messageId) : last++, phase: whose(m) ? "found" : cut ? "part" : "returned", from: whose(m), to: "field", batch });
    }
    const named = new Set([...withdrawn.map((m) => m.messageId), ...kept]);
    const missing = waiting.filter((m) => !named.has(m.messageId));
    // Words that came without their id may be those of a message that is named
    // in the queue. It is withdrawn all the same, but its words stand there once.
    const unnamed = withdrawn.filter((m) => !m.messageId).map((m) => m.text ?? "");
    const isTwin = (m: Waiting) => {
      const at = unnamed.findIndex((text) => isText(m, text));
      if (at >= 0) unnamed.splice(at, 1);
      return at >= 0;
    };
    for (const m of missing) hold(m, { twin: isTwin(m) });
    for (const m of missing) void this.bringBack(m.messageId);
  };

  /** A stop that was pressed before the page was loaded anew still counts, as
   *  long as its turn runs. */
  private resumeStop() {
    if (this.resumed) return;
    this.resumed = true;
    const stop = this.held ?? this.outboxStore.heldStop();
    if (!stop || this.snap.stopping) return;
    if (this.snap.timeline.work?.split(" ").includes(stop.turn)) return this.hold(stop, this.now());
    this.held = null;
    this.outboxStore.holdStop(null);
  }

  /** Tried again by itself every few seconds. */
  private hold(stop: HeldStop, since: number) {
    this.held = stop;
    this.heldSince = since;
    this.set({ stopHeld: this.snap.timeline.work });
    clearTimeout(this.heldTimer);
    this.heldTimer = setTimeout(() => void this.sendHeld(), HELD_MS);
  }

  /** The stop that could not leave goes out, if what it was meant for still runs. */
  private async sendHeld() {
    const { held, heldSince } = this;
    if (!held || !this.running) return;
    clearTimeout(this.heldTimer);
    this.held = null;
    const { work } = this.snap.timeline;
    if (!work?.split(" ").includes(held.turn)) {
      this.outboxStore.holdStop(null);
      return this.set({ stopHeld: null });
    }
    this.stopSeen = lastStopOf(this.snap.store);
    const press = ++this.presses;
    const current = () => press === this.presses;
    this.set({ stopHeld: null, stopping: work });
    clearTimeout(this.stopTimer);
    this.stopTimer = setTimeout(() => this.stopUnanswered(), STOP_PATIENCE_MS);
    try {
      const said = await this.transport.cancel(held).catch((e: unknown) => {
        const next = e instanceof Refused && e.status === 422 ? this.simpler(held, e, work, heldSince) : null;
        if (!next) throw e;
        return this.transport.cancel(next);
      });
      this.settleHeld(held, said);
      if (current()) this.nothingStopped(said);
      // What has no id stands only here.
      for (const m of said?.withdrawn ?? []) if (!m.messageId) this.keep({ messageId: this.newId(), text: m.text ?? "", attachments: m.attachments ?? [], after: this.end(), createdAt: this.now(), phase: "found", from: whoseIs(m, "other") ?? "other" });
    } catch (e) {
      if (isSignedOut(e)) this.signedOut();
      if (!current()) return;
      clearTimeout(this.stopTimer);
      this.set({ stopping: null });
      if (isSignedOut(e)) return;
      // `turn_over`, `nothing_running`: what was to be stopped has ended by itself.
      // This chat cannot stop one turn alone: whether to stop what runs now is the operator's word.
      if (e instanceof Refused && e.reason === "unsupported") return this.stopUnanswered();
      if (e instanceof Refused) return ["turn_over", "nothing_running"].includes(e.reason) ? undefined : this.notify(e.reason);
      if (e instanceof Unreachable && e.said.reason) {
        // The first try arrived, and nobody knows its outcome; its id says so for
        // good. Once more under a new one: with its turn named it can end nothing else.
        if (this.heldAnew) return this.stopUnanswered();
        this.heldAnew = true;
        return this.hold({ ...held, stopId: this.newId() }, heldSince);
      }
      // There is a connection, and still nobody takes the stop: that is said.
      if (this.snap.link.kind === "ok" && this.now() - heldSince > STOP_PATIENCE_MS) return this.stopUnanswered();
      this.hold(held, heldSince);
    } finally {
      if (current() && !this.held) this.outboxStore.holdStop(null);
    }
  }

  /** A stop always stops: what the server cannot do is left out, as long as the
   *  same work still runs. Its lists first, then its turn: without that it means
   *  whatever runs, so only just after the press. Null: nothing left to leave out. */
  private simpler(asked: Stop, { status, reason }: Refused, work: string, since: number): Stop | null {
    const { turn } = asked;
    if (!this.snap.timeline.work || (turn ? !this.snap.timeline.work.split(" ").includes(turn) : this.snap.timeline.work !== work)) return null;
    const fresh = this.now() - since < FRESH_MS;
    if (status === 422 && asked.own && (turn || fresh)) return { stopId: this.newId(), ...(turn ? { turn } : {}) };
    if (reason === "unsupported" && turn && fresh) return { ...asked, stopId: this.newId(), turn: undefined };
    return null;
  }

  /** What was to be stopped had ended, which is what was wanted. Or it goes on
   *  beside the next message: then the operator decides. */
  private nothingStopped(said: Stopped | undefined) {
    if (said?.stopped !== false) return;
    clearTimeout(this.stopTimer);
    this.set({ stopping: null });
    if (said.reason !== "turn_over") this.notify(said.reason || "stop_unanswered");
  }

  /** The words this device holds for it since the press: the answer has them,
   *  or names them as kept, or they are asked for once more. Asking had come to
   *  an end if it took long. */
  private settleHeld(stop: HeldStop, said: Stopped | undefined) {
    const kept = (said?.kept ?? []).filter((id) => stop.own?.includes(id) && this.itemOf(id));
    for (const id of stop.own ?? []) {
      const item = this.itemOf(id);
      if (item?.phase !== "returning" && item?.phase !== "unreturned") continue;
      const back = said?.withdrawn?.find((m) => m.messageId === id);
      if (kept.includes(id)) this.forget(id);
      else if (back) {
        this.asking.delete(id);
        this.cameBack(id, back);
      } else if (item.phase === "unreturned") this.returnAgain(id);
    }
    if (!kept.length) return;
    this.set({ kept: new Set([...this.snap.kept, ...kept]) });
    this.notify("kept");
  }

  /** It stands above the field as long as it matters; the notice alone would go. */
  private stopUnanswered() {
    const { work } = this.snap.timeline;
    this.set({ stopping: null, stopOpen: work });
    // Nothing works any more, so there is nothing to doubt and nothing to stop.
    if (work) this.notify("stop_unanswered");
  }

  readonly answer = async (key: string, action: "accept" | "decline" | "cancel", content?: Record<string, unknown>, question?: string | null): Promise<boolean> => {
    const arrived = () => !!content && sameAnswer(this.snap.answered.get(key), content);
    if (arrived()) return true;
    if (action === "accept" && content) this.tried.set(key, content);
    try {
      await this.transport.answer(key, action, content, question);
      return true;
    } catch (e) {
      if (isSignedOut(e)) this.signedOut();
      // Its entry can be faster than the answer to this request.
      if (arrived()) return true;
      this.notify(e instanceof Refused && e.reason === "conflict" ? "already_answered" : reasonOf(e), key);
      return false;
    }
  };

  /** `false`: it did not go through, and that is said. */
  readonly setMode = async (mode: string): Promise<boolean> => {
    try {
      await this.transport.setMode(mode);
      this.dismissBusy();
      return true;
    } catch (e) {
      this.failed(e);
      return false;
    }
  };

  /** Asks for one of `state.effort.levels`. `null`: the server took it, and what
   *  came of it is `state.effort.confirmed`, not this answer. Otherwise the code
   *  of the "no", for the one who asked: nothing was changed, and a word on the
   *  sheet says so, not a notice above the field. */
  readonly setEffort = async (level: string): Promise<string | null> => {
    try {
      await this.transport.setEffort(level);
      this.ask();
      return null;
    } catch (e) {
      if (isSignedOut(e)) this.signedOut();
      return reasonOf(e);
    }
  };

  /** What came of it stands in the state. That there is nothing to open any more
   *  is what was wanted. */
  readonly openNow = async (): Promise<void> => {
    try {
      await this.transport.openNow();
      this.ask();
    } catch (e) {
      if (!(e instanceof Refused && e.reason === "nothing_to_open")) this.failed(e);
    }
  };

  /** Always taken, also when the agent offers no modes any more. */
  readonly planOff = (): Promise<boolean> => this.setMode("default");

  readonly commands = (signal: AbortSignal) => this.transport.commands(signal);

  readonly files = (query: string, signal: AbortSignal) => this.transport.files(query, signal);

  readonly upload = (file: File, signal: AbortSignal) => this.transport.upload(file, signal);

  readonly setTold = (what: Told) => {
    this.outboxStore.setTold(what);
    this.set({ told: { ...this.snap.told, [what]: true } });
  };

  readonly draft = (): Draft => this.outboxStore.draft();
  readonly saveDraft = (draft: Draft): void => this.outboxStore.saveDraft(draft);
  /** After signing out everything stored is gone: nobody took this one. */
  readonly isDraftTaken = (e: Pick<StorageEvent, "key" | "newValue">): boolean => this.outboxStore.valid() && this.outboxStore.isDraftTaken(e);
  /** What another tab has not sent. `left`: that tab is gone, so it is ours. */
  readonly otherDraft = async (): Promise<(OtherDraft & { left: boolean }) | null> => {
    await this.options.tab?.settled;
    const open = (await this.options.tab?.open()) ?? new Set<string>();
    const [mine, others] = [this.outboxStore.draft(), this.outboxStore.otherDrafts()];
    const same = (d: Draft) => d.text === mine.text && !d.files.length && (d.quotes ?? []).join("\0") === (mine.quotes ?? []).join("\0");
    const found = others.find((d) => !open.has(d.tab) && !same(d)) ?? others.find((d) => !same(d));
    return found ? { ...found, left: !open.has(found.tab) } : null;
  };
  readonly dropDraft = (tab: string): void => this.outboxStore.dropDraft(tab);

  private notify(code: string, of?: string) {
    this.set({ notice: { code, at: this.now(), ...(of ? { of } : {}) } });
  }
  /** Says why. Who has the places stays longer than a notice: it leads there. */
  private failed(e: unknown) {
    if (e instanceof Refused && e.busy) this.noPlace(e.busy);
    else this.notify(reasonOf(e));
  }
  readonly dismissBusy = () => {
    clearTimeout(this.busyTimer);
    if (this.snap.busy) this.set({ busy: null });
  };
  private noPlace(busy: Busy) {
    this.set({ busy });
    this.watchBusy();
  }
  /** Who has the places changes while the note stands there. */
  private watchBusy() {
    clearTimeout(this.busyTimer);
    if (!this.running || this.resting || !this.snap.busy?.chats.length) return;
    this.busyTimer = setTimeout(async () => {
      const asked = this.snap.busy;
      if (!asked) return;
      // Nobody answers for one of them: then it stays as it was said.
      const works = await Promise.all(asked.chats.map((c) => this.transport.works(c.chatId).catch(() => "unknown" as const)));
      if (this.snap.busy !== asked) return;
      const chats = asked.chats.filter((_, n) => works[n] !== "no");
      if (chats.length < asked.chats.length) this.set({ busy: { ...asked, chats, free: true } });
      this.watchBusy();
    }, BUSY_MS);
  }
  readonly dismissNotice = () => this.set({ notice: null });
}
