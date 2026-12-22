/**
 * An open chat: loads it, keeps the live stream, catches up after a dead zone
 * and carries the operator's commands. Framework-free; `useChat` puts it into
 * React. Everything shown about the agent comes from `buildTimeline`; what
 * lives here is only what this device knows about itself (its connection, its
 * unsent messages, a command under way).
 */
import { createOutbox, type Outbox, type OutboxItem, type Told } from "./outbox";
import { EMPTY, comparePosition, reduce, visibleEntries, type ChatAction, type ChatStore, type Position } from "./store";
import { buildTimeline, isReadable, type MessageItem, type Timeline } from "./timeline";
import { Refused, type StreamFrame, type Transport, type Withdrawn } from "./transport";
import type { SentAttachment } from "./types";

/** Shorter interruptions are not worth a word. */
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
/** After this long without its entry the server is asked what became of an
 *  accepted message, then after twice as long, and so on. */
const ACCEPTED_KEPT_MS = 60_000;
const ACCEPTED_ASKED = 5;
/** An attempt of a page that is gone can still arrive for this long. */
const LATE_MS = 20_000;
/** A stop nobody says anything about can be tried again after this. */
export const STOP_PATIENCE_MS = 60_000;
const FRAME_MS = 16;
const RETRY_BASE_MS = 1_000;
const RETRY_MAX_MS = 15_000;

export type Link =
  | { kind: "ok" }
  /** `since`: what is on screen is as of then. */
  | { kind: "lost"; since: number }
  /** The sign-in ran out or was ended. Not tried again by itself. */
  | { kind: "signed_out" }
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
}

export interface ChatSnapshot {
  store: ChatStore;
  timeline: Timeline;
  /** The first page could not be loaded; it is tried again by itself. */
  loadFailed: string | null;
  loadingOlder: boolean;
  link: Link;
  away: Away | null;
  outbox: OutboxItem[];
  /** Discarded just now, can still be brought back. */
  discarded: OutboxItem | null;
  /** Server messages this device is sending again right now. */
  retrying: ReadonlySet<string>;
  /** What this device asked to stop (`Timeline.work`), until its end arrives. */
  stopping: string | null;
  /** What was said once and read on this device. */
  told: Record<Told, boolean>;
  /** A command that failed, as a code. */
  notice: Notice | null;
  /** `/new` or `/clear` opened this chat: go there. */
  newChat: string | null;
}

export interface SessionOptions {
  /** Who is signed in: unsent messages belong to a person. */
  userId?: string;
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
const isReturning = (i: OutboxItem) => i.phase === "returning" || i.phase === "returned";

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
  private attempt = 0;
  private retryTimer: ReturnType<typeof setTimeout> | undefined;
  private graceTimer: ReturnType<typeof setTimeout> | undefined;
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

  constructor(chatId: string, private readonly transport: Transport, options: SessionOptions = {}) {
    const storage = options.storage !== undefined ? options.storage : typeof window === "undefined" ? null : window.localStorage;
    this.outboxStore = createOutbox(chatId, storage, options.userId ?? "");
    this.online = options.online ?? (() => typeof navigator === "undefined" || navigator.onLine);
    this.now = options.now ?? Date.now;
    this.newId = options.newId ?? (() => crypto.randomUUID());
    this.snap = {
      store: EMPTY,
      timeline: buildTimeline(EMPTY),
      loadFailed: null,
      loadingOlder: false,
      link: { kind: "ok" },
      away: null,
      // On its way when the page closed: nobody knows yet. And whoever sees
      // this page again may have signed in since.
      outbox: this.outboxStore.load().map((i) => (i.phase === "sending" ? { ...i, phase: "unconfirmed" } : i.reason === "signed_out" ? { ...i, reason: undefined } : i)),
      discarded: null,
      retrying: new Set(),
      stopping: null,
      told: { incomplete: this.outboxStore.told("incomplete"), plan: this.outboxStore.told("plan") },
      notice: null,
      newChat: null,
    };
  }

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
  private queue(action: ChatAction) {
    this.queued.push(action);
    this.flushTimer ??= setTimeout(this.flush, FRAME_MS);
  }
  private readonly flush = () => {
    clearTimeout(this.flushTimer);
    this.flushTimer = undefined;
    if (this.queued.length) this.apply(...this.queued.splice(0));
  };

  private apply(...actions: ChatAction[]) {
    const store = actions.reduce(reduce, this.snap.store);
    if (store === this.snap.store) return;
    const timeline = buildTimeline(store, this.snap.timeline);
    const patch: Partial<ChatSnapshot> = { store, timeline };
    const arrived = this.snap.outbox.filter((i) => !isReturning(i) && timeline.messageIds.has(i.messageId));
    if (arrived.length) {
      for (const i of arrived) this.outboxStore.remove(i.messageId);
      patch.outbox = this.snap.outbox.filter((i) => !arrived.includes(i));
    }
    // Over when nothing of it works any more, or when a new word about a stop
    // came: it can also say that nobody could confirm it, once more.
    if (this.snap.stopping && (timeline.work !== this.snap.stopping || lastStopOf(store) !== this.stopSeen)) {
      clearTimeout(this.stopTimer);
      patch.stopping = null;
    }
    this.set(patch);
  }

  // ── connection ────────────────────────────────────────────────────────────

  start() {
    if (this.running) return;
    this.running = true;
    void this.connect();
  }

  stop() {
    this.flush();
    this.running = false;
    this.generation++;
    this.closeStream?.();
    this.closeStream = null;
    clearTimeout(this.retryTimer);
    clearTimeout(this.graceTimer);
    clearTimeout(this.undoTimer);
    clearTimeout(this.backTimer);
    clearTimeout(this.stopTimer);
    for (const id of this.watching.values()) clearTimeout(id);
    this.watching.clear();
    this.asking.clear();
  }

  /** The device came back (network, foreground): do not wait for a timer. A
   *  stream that was silent for longer than the server's pings died unnoticed. */
  readonly wake = () => {
    if (!this.running || (this.closeStream && this.now() - this.heardAt < QUIET_MS)) return;
    if (this.closeStream) this.dropped();
    this.attempt = 1;
    void this.connect();
  };

  /** The device says it has no network: no need to wait for a timeout. */
  readonly sleep = () => {
    if (this.running && this.closeStream) this.dropped();
  };

  private async connect() {
    this.flush();
    const generation = ++this.generation;
    clearTimeout(this.retryTimer);
    this.closeStream?.();
    this.closeStream = null;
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
    } else if (this.attempt > 0) {
      // After a break: was it the connection, or is the chat gone by now?
      try {
        await this.transport.probe(this.snap.store.rev);
      } catch (e) {
        if (generation !== this.generation || this.isGone(e)) return;
        if (isSignedOut(e)) return this.signedOut();
        return this.dropped();
      }
      if (generation !== this.generation) return;
    }
    this.heardAt = this.now();
    this.closeStream = this.transport.stream(this.snap.store.rev, {
      onFrame: (frame) => generation === this.generation && this.onFrame(frame),
      onClosed: () => generation === this.generation && this.dropped(),
    });
  }

  /** Asking again cannot help: only signing in does. Coming back to the page
   *  (`wake`) tries once more, in case it happened in another tab. */
  private signedOut() {
    if (!this.running || this.snap.link.kind === "signed_out") return;
    this.flush();
    this.generation++;
    this.closeStream?.();
    this.closeStream = null;
    clearTimeout(this.retryTimer);
    clearTimeout(this.graceTimer);
    clearTimeout(this.backTimer);
    this.knownAtLoss ??= this.snap.store.loaded ? new Set(this.snap.store.entries.keys()) : null;
    this.set({ link: { kind: "signed_out" }, away: null, ...(this.snap.store.loaded ? {} : { loadFailed: "signed_out" }) });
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
    if (!this.running) return;
    if (!this.knownAtLoss && this.snap.store.loaded) {
      this.knownAtLoss = new Set(this.snap.store.entries.keys());
      clearTimeout(this.backTimer);
      const since = this.now();
      this.graceTimer = setTimeout(() => this.set({ link: { kind: "lost", since }, away: null }), LOST_GRACE_MS);
    }
    const delay = Math.min(RETRY_BASE_MS * 2 ** this.attempt++, RETRY_MAX_MS);
    this.retryTimer = setTimeout(() => void this.connect(), delay);
  }

  /** The only place that may say "nothing missed" (§7.4). */
  private caughtUp() {
    this.attempt = 0;
    clearTimeout(this.graceTimer);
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
    for (const i of this.snap.outbox) {
      if (i.phase === "unconfirmed") void this.clarify(i.messageId);
      else if (i.phase === "returning") void this.bringBack(i.messageId);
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
      // A reload in between has replaced the part this page belongs to.
      if (this.snap.store.from && comparePosition(this.snap.store.from, store.from) === 0) this.apply({ type: "older", page });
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
    this.set({ outbox: [...this.snap.outbox, item] });
    void this.post(item);
    // Whoever writes on has seen what came in meanwhile.
    this.dismissLink();
  };

  private async post(item: OutboxItem) {
    const id = item.messageId;
    // Without a network nothing leaves the device: certain, no need to ask.
    if (!this.online()) return this.setItem(id, item.unsure ? { phase: "unconfirmed" } : { phase: "failed", reason: "no_connection" });
    try {
      const { newChat } = await this.transport.send({ messageId: id, text: item.text, attachments: item.attachments });
      this.signedIn();
      if (newChat) {
        this.forget(id);
        return this.set({ newChat: newChat.id });
      }
      if (this.itemOf(id)?.phase !== "sending" && this.itemOf(id)?.phase !== "unconfirmed") return;
      this.setItem(id, { phase: "accepted", reason: undefined, unsure: false });
      this.watch(id, ACCEPTED_KEPT_MS);
    } catch (e) {
      if (isSignedOut(e)) this.signedOut();
      else if (e instanceof Refused) this.signedIn();
      if (e instanceof Refused) {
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
        if (known || this.now() >= late) return this.settle(messageId, known);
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
  private settle(messageId: string, known: { delivery: { state: string } | null } | null) {
    this.asking.delete(messageId);
    const item = this.itemOf(messageId);
    if (!item) return;
    if (!known) return this.setItem(messageId, { phase: "failed", reason: "no_connection", unsure: false });
    if (known.delivery?.state === "withdrawn") return this.setItem(messageId, { phase: "failed", reason: "message_withdrawn", unsure: false });
    // Its turn is over and its entry stands on an older page.
    if (known.delivery?.state === "ended" && this.now() - item.createdAt > ACCEPTED_KEPT_MS) return this.forget(messageId);
    this.setItem(messageId, { phase: "accepted", reason: undefined, unsure: false });
    this.watch(messageId, ACCEPTED_KEPT_MS);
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
      if (known !== undefined) this.settle(messageId, known);
      if (this.itemOf(messageId)?.phase === "accepted") this.watch(messageId, ACCEPTED_KEPT_MS * 2 ** (asked + 1), asked + 1);
    }, delay));
  }

  /** "Try again" for a message that is still on this device. Same id. */
  readonly retryLocal = (messageId: string): void => {
    const item = this.snap.outbox.find((i) => i.messageId === messageId);
    if (!item || (item.phase !== "failed" && item.phase !== "unconfirmed")) return;
    this.asking.delete(messageId);
    this.setItem(messageId, { phase: "sending", reason: undefined, triedAt: this.now() });
    void this.post(item);
  };

  readonly discard = (messageId: string): void => {
    const item = this.snap.outbox.find((i) => i.messageId === messageId);
    // Unconfirmed: it may have arrived, so there is nothing to promise yet.
    if (!item || item.phase !== "failed") return;
    this.forget(messageId);
    this.toBin(item);
    void this.withdraw(messageId);
  };

  private toBin(item: OutboxItem) {
    clearTimeout(this.undoTimer);
    this.undoTimer = setTimeout(() => this.set({ discarded: null }), UNDO_MS);
    this.set({ discarded: item });
  }

  /** Back as a new message: the old id is withdrawn for good. */
  readonly undoDiscard = (): void => {
    const old = this.snap.discarded;
    if (!old) return;
    clearTimeout(this.undoTimer);
    const item: OutboxItem = { ...old, messageId: this.newId(), phase: "failed", to: undefined, unsure: false };
    this.outboxStore.save(item);
    this.set({ outbox: [...this.snap.outbox, item].sort((a, b) => a.createdAt - b.createdAt), discarded: null });
  };

  /** Puts a failed message into the field to change it. */
  readonly edit = (messageId: string): void => {
    const item = this.itemOf(messageId);
    if (!item || item.phase !== "failed") return;
    // Files the server does not know any more cannot go out again.
    this.setItem(messageId, { phase: "returned", to: "field", ...(item.reason === "attachment_unknown" ? { attachments: [] } : {}) });
    void this.withdraw(messageId);
  };

  /** Nothing of this id may arrive any more, also not a late request. */
  private async withdraw(messageId: string) {
    for (let tries = 0; tries < 4 && this.running; tries++) {
      try {
        await this.transport.retract(messageId);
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
  readonly tryAgain = (item: MessageItem): void => (item.status.kind === "empty" ? this.send(item.text, item.attachments) : void this.retrySent(item));

  /** "Try again" for a message the server has: lost on the way to the agent, or
   *  its turn broke. By its id alone: the server has the whole text, this device
   *  may only have a preview. After an empty
   *  answer the turn is done: that is a new message (`send`). */
  readonly retrySent = async (item: MessageItem): Promise<void> => {
    const id = item.messageId;
    if (!id || this.snap.retrying.has(id)) return;
    this.set({ retrying: new Set(this.snap.retrying).add(id) });
    try {
      const { duplicate } = await this.transport.again(id);
      if (duplicate) this.notify("already_arrived");
    } catch (e) {
      this.notify(reasonOf(e));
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
    const shown = this.snap.timeline.items.find((i): i is MessageItem => i.type === "message" && i.messageId === messageId);
    if (!shown || this.itemOf(messageId)) return;
    this.keep({ messageId, text: shown.text, attachments: shown.attachments, after: this.end(), createdAt: this.now(), phase: "returning", to });
    await this.bringBack(messageId);
  };

  private keep(item: OutboxItem) {
    this.outboxStore.save(item);
    this.set({ outbox: [...this.snap.outbox.filter((i) => i.messageId !== item.messageId), item] });
  }
  private end(): Position | null {
    const last = visibleEntries(this.snap.store).at(-1);
    return last ? { ts: last.ts, seq: last.seq } : null;
  }

  /** The first try is waited for, further ones go on by themselves. */
  private async bringBack(messageId: string, tries = 0): Promise<void> {
    const current = this.claim(messageId);
    try {
      const back = await this.transport.retract(messageId);
      if (current()) this.cameBack(messageId, back);
    } catch (e) {
      if (!current()) return;
      if (isSignedOut(e)) return this.signedOut();
      if (e instanceof Refused && e.status !== 429) {
        this.forget(messageId);
        if (e.reason !== "nothing_running") this.notify(e.reason === "already_running" ? "already_arrived" : e.reason);
        return;
      }
      if (tries < ASK_TRIES) setTimeout(() => current() && void this.bringBack(messageId, tries + 1), askDelay(tries));
    }
  }

  private cameBack(messageId: string, back: Withdrawn | undefined) {
    const item = this.itemOf(messageId);
    if (!item) return;
    const whole: OutboxItem = { ...item, text: back?.text || item.text, attachments: back?.attachments?.length ? back.attachments : item.attachments, phase: "returned" };
    if (item.to !== "bin") return this.setItem(messageId, whole);
    this.forget(messageId);
    this.toBin(whole);
  }

  /** The field has it now. */
  readonly taken = (messageId: string): void => this.forget(messageId);

  // ── the other commands ────────────────────────────────────────────────────

  /** Stops everything of this chat that works, a helper without a turn too;
   *  first of all the stop, then what waits comes back into the field, so that
   *  it does not begin the next turn. */
  readonly cancel = async (): Promise<void> => {
    const { work, items } = this.snap.timeline;
    if (!work || this.snap.stopping === work) return;
    this.stopSeen = lastStopOf(this.snap.store);
    this.set({ stopping: work });
    clearTimeout(this.stopTimer);
    this.stopTimer = setTimeout(() => {
      this.set({ stopping: null });
      this.notify("stop_unanswered");
    }, STOP_PATIENCE_MS);
    const waiting = items.flatMap((i) => (i.type === "message" && i.messageId && ["queued", "accepted", "starting"].includes(i.status.kind) ? [i.messageId] : []));
    try {
      const { withdrawn = [] } = (await this.transport.cancel()) ?? {};
      const [after, now] = [this.end(), this.now()];
      withdrawn.forEach((m, n) => this.keep({ messageId: m.messageId, text: m.text ?? "", attachments: m.attachments ?? [], after, createdAt: now + n, phase: "returned", to: "field" }));
    } catch (e) {
      // "Nothing runs" is what was asked for: the end is on its way.
      const fine = e instanceof Refused && e.reason === "nothing_running";
      clearTimeout(this.stopTimer);
      this.set({ stopping: null });
      if (isSignedOut(e)) this.signedOut();
      else if (!fine) this.notify(reasonOf(e));
      // The answer got lost: they may be withdrawn, and only their ids bring
      // the words back.
      if (!(e instanceof Refused)) for (const id of waiting) void this.retract(id);
    }
  };

  readonly answer = async (key: string, action: "accept" | "decline" | "cancel", content?: Record<string, unknown>): Promise<boolean> => {
    try {
      await this.transport.answer(key, action, content);
      return true;
    } catch (e) {
      if (isSignedOut(e)) this.signedOut();
      this.notify(e instanceof Refused && e.reason === "conflict" ? "already_answered" : reasonOf(e));
      return false;
    }
  };

  readonly setMode = async (mode: string): Promise<void> => {
    try {
      await this.transport.setMode(mode);
    } catch (e) {
      this.notify(reasonOf(e));
    }
  };

  readonly upload = (file: File, signal: AbortSignal) => this.transport.upload(file, signal);

  readonly setTold = (what: Told) => {
    this.outboxStore.setTold(what);
    this.set({ told: { ...this.snap.told, [what]: true } });
  };

  readonly draft = (): string => this.outboxStore.draft();
  readonly saveDraft = (text: string): void => this.outboxStore.saveDraft(text);

  private notify(code: string) {
    this.set({ notice: { code, at: this.now() } });
  }
  readonly dismissNotice = () => this.set({ notice: null });
}
