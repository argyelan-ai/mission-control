/**
 * The server side of the read contract (`chat_core/write.py`, `read.py`) in
 * memory: entries with rev and seq, deletions as `resetRev`, pages, and the
 * stream of what changed since a rev.
 */
import type { ChatEntry, ChatStateDoc, EntriesPage, EntryEvent } from "../types";
import type { StreamFrame, StreamHandlers, Transport } from "../transport";
import { Refused, Unreachable } from "../transport";
import { comparePosition } from "../store";

export class FakeServer {
  entries = new Map<string, ChatEntry>();
  nextRev = 1;
  resetRev = 0;
  nextSeq = 1;
  state: ChatStateDoc | null = null;
  pageSize = 1000;
  reachable = true;
  deleted = false;
  open = new Set<StreamHandlers>();

  write(id: string, event: EntryEvent, at: { ts?: string | null; turnId?: string | null } = {}): ChatEntry {
    const old = this.entries.get(id);
    const entry: ChatEntry = {
      id,
      rev: this.nextRev++,
      seq: old?.seq ?? this.nextSeq++,
      ts: old ? old.ts : at.ts === undefined ? stamp(this.nextSeq) : at.ts,
      turnId: old ? old.turnId : (at.turnId ?? null),
      event,
    };
    this.entries.set(id, entry);
    this.push({ type: "entry", entry });
    return entry;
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
    return { entries: all.slice(start, end), rev: this.nextRev - 1, resetRev: this.resetRev, hasMore: start > 0, reload: false, state: this.state };
  }

  /** What `…/events?after_rev=N` sends first. */
  catchUp(after: number): StreamFrame[] {
    if (after < this.resetRev || after >= this.nextRev) return [{ type: "reload" }];
    const changed = [...this.entries.values()].filter((e) => e.rev > after).sort((a, b) => a.rev - b.rev);
    return [...changed.map((entry): StreamFrame => ({ type: "entry", entry })), { type: "caught_up", rev: this.nextRev - 1 }];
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
      probe: () => reach(() => null),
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
      retract: () => reach(() => undefined),
      cancel: () => reach(() => undefined),
      answer: () => reach(() => undefined),
      setMode: () => reach(() => undefined),
      upload: () => reach(() => ({ id: "a", name: "a" })),
      ...over,
    };
  }
}

export const stamp = (n: number) => new Date(Date.UTC(2026, 0, 5, 9, 0, n)).toISOString().replace("Z", "000+00:00");

const base = (ts: string) => ({ uuid: "u", ts });
export const said = (text: string, messageId: string, more: object = {}): EntryEvent => ({ kind: "message", ...base(stamp(0)), role: "user", text, model: null, sidechain: false, messageId, ...more });
export const answer = (text: string): EntryEvent => ({ kind: "message", ...base(stamp(0)), role: "assistant", text, model: null, sidechain: false });
export const thought = (text: string): EntryEvent => ({ kind: "thinking", ...base(stamp(0)), text, sidechain: false });
export const tool = (title: string, status: "running" | "done" | "error", more: object = {}): EntryEvent => ({
  kind: "tool", ...base(stamp(0)), name: "bash", title, detail: {}, toolUseId: title, result: status === "running" ? null : "ok", status, stats: null, sidechain: false, ...more,
});
export const turn = (turnId: string, status: "running" | "ended", more: object = {}): EntryEvent => ({ kind: "turn", turnId, status, startedAt: stamp(1), endedAt: status === "ended" ? stamp(9) : null, reason: status === "ended" ? "completed" : null, ...more });
