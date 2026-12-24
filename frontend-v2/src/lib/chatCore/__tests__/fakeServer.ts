/**
 * The server side of the read contract (`chat_core/write.py`, `read.py`) in
 * memory: entries with rev and seq, deletions as `resetRev`, pages, and the
 * stream of what changed since a rev.
 */
import type { ChatEntry, ChatStateDoc, EntriesPage, EntryEvent, LivePart, ToolEvent } from "../types";
import type { StreamFrame, StreamHandlers, Transport } from "../transport";
import { Refused, Unreachable } from "../transport";
import { comparePosition } from "../store";

export class FakeServer {
  entries = new Map<string, ChatEntry>();
  nextRev = 1;
  resetRev = 0;
  nextSeq = 1;
  state: ChatStateDoc | null = null;
  /** Keeps a state document of its own from the turns, as the real one does. */
  tellsState = false;
  live: LivePart[] = [];
  pageSize = 1000;
  reachable = true;
  deleted = false;
  open = new Set<StreamHandlers>();

  /** `id` is also the entry's key. */
  write(id: string, event: EntryEvent, at: { ts?: string | null; turn?: string | null } = {}): ChatEntry {
    const old = this.entries.get(id);
    const seq = old?.seq ?? this.nextSeq++;
    const ts = old ? old.ts : at.ts === undefined ? stamp(seq) : at.ts;
    const entry: ChatEntry = { id, key: id, rev: this.nextRev++, seq, ts, turn: old ? old.turn : (at.turn ?? null), event: { ts, ...event } };
    this.entries.set(id, entry);
    this.push({ type: "entry", entry });
    if (this.tellsState && !this.state) this.push({ type: "state", state: this.doc()! });
    return entry;
  }

  private doc(): ChatStateDoc | null {
    if (this.state || !this.tellsState) return this.state;
    const works = [...this.entries.values()].some((e) => e.event.kind === "turn" && e.event.status === "running");
    return state(this.nextRev - 1, { working: works ? "yes" : "no" });
  }

  /** A new state document, as the stream sends it. */
  say(state: ChatStateDoc) {
    this.state = state;
    this.push({ type: "state", state });
  }

  remove(id: string) {
    this.entries.delete(id);
    this.resetRev = this.nextRev++;
    this.push({ type: "reload" });
  }

  push(frame: StreamFrame) {
    for (const h of [...this.open]) {
      h.onFrame(frame);
      if (frame.type === "reload") this.open.delete(h);
    }
  }

  cut() {
    const open = [...this.open];
    this.open.clear();
    for (const h of open) h.onClosed();
  }

  sorted(): ChatEntry[] {
    return [...this.entries.values()].sort(comparePosition);
  }

  page(before?: string): EntriesPage {
    const all = this.sorted();
    const end = before ? all.findIndex((e) => e.id === before) : all.length;
    const start = Math.max(0, end - this.pageSize);
    return { entries: all.slice(start, end), rev: this.nextRev - 1, resetRev: this.resetRev, hasMore: start > 0, reload: false, state: this.doc() };
  }

  /** What `…/events?after_rev=N` sends first. */
  catchUp(after: number): StreamFrame[] {
    if (after < this.resetRev || after >= this.nextRev) return [{ type: "reload" }];
    const changed = [...this.entries.values()].filter((e) => e.rev > after).sort((a, b) => a.rev - b.rev);
    return [
      ...changed.map((entry): StreamFrame => ({ type: "entry", entry })),
      ...(this.doc() ? [{ type: "state", state: this.doc() } as StreamFrame, { type: "live", parts: this.live } as StreamFrame] : []),
      { type: "caught_up", rev: this.nextRev - 1 },
    ];
  }

  transport(over: Partial<Transport> = {}): Transport {
    const reach = async <T>(fn: () => T): Promise<T> => {
      await Promise.resolve();
      if (!this.reachable) throw new Unreachable("down");
      if (this.deleted) throw new Refused(404, "chat_gone");
      return fn();
    };
    return {
      newest: () => reach(() => this.page()),
      older: (before) => reach(() => this.page(before)),
      changes: (after) => reach(() => {
        const reload = after < this.resetRev || after >= this.nextRev;
        return { ...this.page(), entries: reload ? [] : [...this.entries.values()].filter((e) => e.rev > after).sort((a, b) => a.rev - b.rev), hasMore: false, reload };
      }),
      works: () => reach(() => "yes" as const),
      stream: (after, handlers) => {
        let on = true;
        void reach(() => {
          if (!on) return;
          const frames = this.catchUp(after);
          if (frames.at(-1)?.type === "caught_up") this.open.add(handlers);
          for (const f of frames) if (on) handlers.onFrame(f);
        }).catch(() => on && handlers.onClosed());
        return () => {
          on = false;
          this.open.delete(handlers);
        };
      },
      send: () => reach(() => ({ delivery: null, duplicate: false })),
      message: () => reach(() => null),
      again: () => reach(() => ({ delivery: null, duplicate: false })),
      retract: () => reach(() => undefined),
      dismiss: () => reach(() => undefined),
      cancel: () => reach(() => undefined),
      answer: () => reach(() => undefined),
      setMode: () => reach(() => undefined),
      setEffort: () => reach(() => undefined),
      openNow: () => reach(() => undefined),
      commands: () => reach(() => ({ commands: [] })),
      files: () => reach(() => ({ root: "/workspace", files: [], truncated: false })),
      upload: () => reach(() => ({ id: "a", name: "a" })),
      ...over,
    };
  }
}

export const stamp = (n: number) => new Date(Date.UTC(2026, 0, 5, 9, 0, n)).toISOString().replace("Z", "000+00:00");

export const said = (text: string, message: string, more: object = {}): EntryEvent => ({ kind: "message", role: "user", origin: "operator", text, message, ...more });
export const answer = (text: string): EntryEvent => ({ kind: "message", role: "assistant", text });
export const thought = (text: string): EntryEvent => ({ kind: "thinking", text });
export const command = (line: string, status: ToolEvent["status"], more: object = {}): EntryEvent => ({
  kind: "tool", tool_kind: "execute", name: "bash", title: `$ ${line}`, input: { command: line }, status, result: status === "running" ? null : "ok", ...more,
});
export const turn = (status: "running" | "ended", more: object = {}): EntryEvent => ({ kind: "turn", status, trigger: "message", ts: stamp(1), ...(status === "ended" ? { ended_at: stamp(9), reason: "completed" } : {}), ...more });
export const state = (rev: number, more: Partial<ChatStateDoc> = {}): ChatStateDoc => ({ rev, working: "no", background: { running: 0, steps: [] }, queue: [], lastStop: null, capabilities: { cancel: "yes", queue: "adapter", messageIds: true, attachments: ["image", "file"], attachmentLimits: { bytes: 5 * 1024 * 1024, count: 2 } }, ...more });
