/**
 * An open chat: loads it, keeps the live stream, catches up after a dead zone
 * and carries the operator's commands. Framework-free; `useChat` puts it into
 * React. Everything shown about the agent comes from `buildTimeline`; what
 * lives here is only what this device knows about itself (its connection, its
 * unsent messages, a command under way).
 */
import { createOutbox, type Outbox, type OutboxItem } from "./outbox";
import { EMPTY, comparePosition, reduce, visibleEntries, type ChatAction, type ChatStore, type Position } from "./store";
import { buildTimeline, isReadable, type MessageItem, type Timeline } from "./timeline";
import { Refused, type StreamFrame, type Transport } from "./transport";
import type { SentAttachment } from "./types";

/** Shorter interruptions are not worth a word. */
export const LOST_GRACE_MS = 3_000;
/** How long a message without an answer says "sending" before it says that
 *  nobody has confirmed it. */
export const UNCONFIRMED_AFTER_MS = 8_000;
export const UNDO_MS = 6_000;
/** The server says something at least every 15 s. */
const QUIET_MS = 17_000;
const CLARIFY_EVERY_MS = 2_000;
/** After this long without its entry the server is asked what became of an
 *  accepted message. */
const ACCEPTED_KEPT_MS = 60_000;
const FRAME_MS = 16;
const RETRY_BASE_MS = 1_000;
const RETRY_MAX_MS = 15_000;

export type Link =
  | { kind: "ok" }
  /** `since`: what is on screen is as of then. */
  | { kind: "lost"; since: number }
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
  /** The word that something is missing was read on this device. */
  toldIncomplete: boolean;
  /** A command that failed, as a code. */
  notice: Notice | null;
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
  /** Entries known when the connection went away; `null` while it is fine. */
  private knownAtLoss: ReadonlySet<string> | null = null;
  private reloaded = false;
  private queued: ChatAction[] = [];
  private flushTimer: ReturnType<typeof setTimeout> | undefined;
  private readonly clarifying = new Map<string, symbol>();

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
      toldIncomplete: this.outboxStore.toldIncomplete(),
      notice: null,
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
    const timeline = buildTimeline(store);
    const patch: Partial<ChatSnapshot> = { store, timeline };
    const arrived = this.snap.outbox.filter((i) => timeline.messageIds.has(i.messageId));
    if (arrived.length) {
      for (const i of arrived) this.outboxStore.remove(i.messageId);
      patch.outbox = this.snap.outbox.filter((i) => !timeline.messageIds.has(i.messageId));
    }
    // Over when nothing of it works any more, or when a new word about a stop
    // came: it can also say that nobody could confirm it, once more.
    if (this.snap.stopping && (timeline.work !== this.snap.stopping || lastStopOf(store) !== this.stopSeen)) patch.stopping = null;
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
        this.set({ loadFailed: reasonOf(e) });
        return this.dropped();
      }
    } else if (this.attempt > 0) {
      // After a break: was it the connection, or is the chat gone by now?
      try {
        await this.transport.probe(this.snap.store.rev);
      } catch (e) {
        if (generation !== this.generation || this.isGone(e)) return;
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

  private isGone(e: unknown): boolean {
    if (!(e instanceof Refused && e.reason === "chat_not_found")) return false;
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
    if (known && this.snap.link.kind === "lost") {
      const reloaded = this.reloaded;
      const fresh = reloaded ? [] : visibleEntries(this.snap.store).filter((e) => !known.has(e.id) && isReadable(e));
      this.set({ link: { kind: "back", reloaded }, away: fresh.length ? { count: fresh.length, firstKey: fresh[0].key } : null });
    }
    this.reloaded = false;
    // Accepted long ago and still no entry: on an older page, or nobody has it.
    const old = this.snap.outbox.filter((i) => i.phase === "accepted" && this.now() - i.createdAt > ACCEPTED_KEPT_MS);
    for (const i of old) void this.clarify(i.messageId);
    for (const i of this.snap.outbox) if (i.phase === "unconfirmed") void this.clarify(i.messageId);
  }

  readonly dismissLink = () => this.set({ link: { kind: "ok" }, away: null });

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

  readonly send = (text: string, attachments: SentAttachment[] = []): void => {
    const last = visibleEntries(this.snap.store).at(-1);
    const after: Position | null = last ? { ts: last.ts, seq: last.seq } : null;
    const item: OutboxItem = { messageId: this.newId(), text, attachments, after, createdAt: this.now(), phase: "sending" };
    this.outboxStore.save(item);
    this.set({ outbox: [...this.snap.outbox, item] });
    void this.post(item);
  };

  private async post(item: OutboxItem) {
    // Without a network nothing leaves the device: certain, no need to ask.
    if (!this.online()) return this.setItem(item.messageId, { phase: "failed", reason: "no_connection" });
    try {
      await this.transport.send({ messageId: item.messageId, text: item.text, attachments: item.attachments });
      this.setItem(item.messageId, { phase: "accepted", reason: undefined });
    } catch (e) {
      if (e instanceof Refused) return this.setItem(item.messageId, { phase: "failed", reason: e.reason });
      setTimeout(() => {
        const now = this.snap.outbox.find((i) => i.messageId === item.messageId);
        if (now?.phase === "sending") this.setItem(item.messageId, { phase: "unconfirmed" });
      }, UNCONFIRMED_AFTER_MS);
      await this.clarify(item.messageId);
    }
  }

  /** Asks the server whether it has the message, until it answers; sends
   *  nothing. A newer attempt for the same id ends the older question. */
  private async clarify(messageId: string) {
    const token = Symbol(messageId);
    this.clarifying.set(messageId, token);
    const current = () => this.running && this.clarifying.get(messageId) === token;
    while (current()) {
      try {
        const known = await this.transport.message(messageId);
        if (!current()) return;
        this.clarifying.delete(messageId);
        const sentAt = this.snap.outbox.find((i) => i.messageId === messageId)?.createdAt ?? 0;
        if (known?.delivery?.state === "ended" && this.now() - sentAt > ACCEPTED_KEPT_MS) return this.forget(messageId);
        return this.setItem(messageId, known ? { phase: "accepted", reason: undefined } : { phase: "failed", reason: "no_connection" });
      } catch (e) {
        if (!current()) return;
        if (e instanceof Refused) {
          this.clarifying.delete(messageId);
          return this.setItem(messageId, { phase: "failed", reason: e.reason });
        }
        await new Promise((r) => setTimeout(r, CLARIFY_EVERY_MS));
      }
    }
  }

  /** Its turn is over and its entry stands on an older page. */
  private forget(messageId: string) {
    this.outboxStore.remove(messageId);
    this.set({ outbox: this.snap.outbox.filter((i) => i.messageId !== messageId) });
  }

  /** "Try again" for a message that is still on this device. Same id. */
  readonly retryLocal = (messageId: string): void => {
    const item = this.snap.outbox.find((i) => i.messageId === messageId);
    if (!item || (item.phase !== "failed" && item.phase !== "unconfirmed")) return;
    this.clarifying.delete(messageId);
    this.setItem(messageId, { phase: "sending", reason: undefined });
    void this.post(item);
  };

  readonly discard = (messageId: string): void => {
    const item = this.snap.outbox.find((i) => i.messageId === messageId);
    // Unconfirmed: it may have arrived, so there is nothing to promise yet.
    if (!item || item.phase !== "failed") return;
    this.outboxStore.remove(messageId);
    clearTimeout(this.undoTimer);
    this.undoTimer = setTimeout(() => this.set({ discarded: null }), UNDO_MS);
    this.set({ outbox: this.snap.outbox.filter((i) => i.messageId !== messageId), discarded: item });
  };

  readonly undoDiscard = (): void => {
    const item = this.snap.discarded;
    if (!item) return;
    clearTimeout(this.undoTimer);
    this.outboxStore.save(item);
    this.set({ outbox: [...this.snap.outbox, item].sort((a, b) => a.createdAt - b.createdAt), discarded: null });
  };

  /** Removes a failed message to edit it: returns what was typed. */
  readonly takeForEdit = (messageId: string): OutboxItem | null => {
    const item = this.snap.outbox.find((i) => i.messageId === messageId);
    if (!item || item.phase !== "failed") return null;
    this.outboxStore.remove(messageId);
    this.set({ outbox: this.snap.outbox.filter((i) => i.messageId !== messageId) });
    return item;
  };

  /** "Try again" for a message the server has: lost on the way to the agent, or
   *  its turn broke. The same id, so the chat keeps one bubble. After an empty
   *  answer the turn is done: that is a new message (`send`). */
  readonly retrySent = async (item: MessageItem): Promise<void> => {
    const id = item.messageId;
    if (!id || this.snap.retrying.has(id)) return;
    this.set({ retrying: new Set(this.snap.retrying).add(id) });
    try {
      const { duplicate } = await this.transport.send({ messageId: id, text: item.text, attachments: item.attachments });
      if (duplicate) this.notify("already_arrived");
    } catch (e) {
      this.notify(reasonOf(e));
    } finally {
      const retrying = new Set(this.snap.retrying);
      retrying.delete(id);
      this.set({ retrying });
    }
  };

  /** Takes a message back that the agent does not have yet. `true` = it is out
   *  of the queue and its text may go back into the field. */
  readonly retract = async (messageId: string): Promise<boolean> => {
    try {
      await this.transport.retract(messageId);
      return true;
    } catch (e) {
      if (e instanceof Refused && e.reason === "message_unknown") return true;
      this.notify(e instanceof Refused && e.reason === "conflict" ? "already_arrived" : reasonOf(e));
      return false;
    }
  };

  // ── the other commands ────────────────────────────────────────────────────

  /** Stops everything of this chat that works, a helper without a turn too. Waiting messages are taken back first, so none
   *  of them starts the next turn; they are returned for the field. */
  readonly cancel = async (): Promise<MessageItem[]> => {
    const { work, items } = this.snap.timeline;
    if (!work || this.snap.stopping === work) return [];
    this.stopSeen = lastStopOf(this.snap.store);
    this.set({ stopping: work });
    const taken: MessageItem[] = [];
    for (const i of items) {
      if (i.type === "message" && i.messageId && i.status.kind === "queued" && (await this.retract(i.messageId))) taken.push(i);
    }
    try {
      await this.transport.cancel();
    } catch (e) {
      // "Nothing runs" is what was asked for: the end is on its way.
      if (!(e instanceof Refused && e.reason === "nothing_running")) this.notify(reasonOf(e));
      this.set({ stopping: null });
    }
    return taken;
  };

  readonly answer = async (key: string, action: "accept" | "decline" | "cancel", content?: Record<string, unknown>): Promise<boolean> => {
    try {
      await this.transport.answer(key, action, content);
      return true;
    } catch (e) {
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

  readonly dismissIncomplete = () => {
    this.outboxStore.setToldIncomplete();
    this.set({ toldIncomplete: true });
  };

  readonly draft = (): string => this.outboxStore.draft();
  readonly saveDraft = (text: string): void => this.outboxStore.saveDraft(text);

  private notify(code: string) {
    this.set({ notice: { code, at: this.now() } });
  }
  readonly dismissNotice = () => this.set({ notice: null });
}
