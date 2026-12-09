/**
 * One registry per extension point (ADR-107 §2). Built-in entries, tests and
 * any later source go through the same `register()`; consumers read only
 * through `all()` / `get()` / `has()` and keep no list of their own.
 */
import { buildingBlock as defaultLookup, type BuildingBlockLookup } from "./buildingBlocks";
import type { EntryBase } from "./types";

export interface Registry<T extends EntryBase> {
  /** The extension point id, e.g. "chat.panel". */
  readonly id: string;
  /** Sorted by (order ?? 1000, registration index). */
  all(): readonly T[];
  get(id: string): T | undefined;
  has(id: string): boolean;
  /** Throws on a duplicate id, a malformed id or an unknown building block.
   *  An entry of a disabled building block is skipped silently (no-op).
   *  Returns "unregister". */
  register(entry: T): () => void;
}

export const ENTRY_ID_RE = /^[a-z0-9][a-z0-9.-]*$/;
const DEFAULT_ORDER = 1000;

export function createRegistry<T extends EntryBase>(
  extensionPointId: string,
  lookup: BuildingBlockLookup = defaultLookup,
): Registry<T> {
  const entries: { entry: T; seq: number }[] = [];
  let seq = 0;
  let sorted: readonly T[] | null = null;

  const find = (id: string) => entries.find((e) => e.entry.id === id)?.entry;

  return {
    id: extensionPointId,
    all() {
      if (!sorted) {
        sorted = [...entries]
          .sort((a, b) => (a.entry.order ?? DEFAULT_ORDER) - (b.entry.order ?? DEFAULT_ORDER) || a.seq - b.seq)
          .map((e) => e.entry);
      }
      return sorted;
    },
    get: find,
    has: (id) => find(id) !== undefined,
    register(entry) {
      if (!ENTRY_ID_RE.test(entry.id)) {
        throw new Error(`${extensionPointId}: malformed entry id "${entry.id}"`);
      }
      const block = lookup(entry.buildingBlock);
      if (!block) {
        throw new Error(`${extensionPointId}: entry "${entry.id}" names unknown building block "${entry.buildingBlock}"`);
      }
      if (!block.enabled) return () => {};
      if (find(entry.id)) {
        throw new Error(`${extensionPointId}: duplicate entry id "${entry.id}"`);
      }
      const record = { entry, seq: seq++ };
      entries.push(record);
      sorted = null;
      return () => {
        const i = entries.indexOf(record);
        if (i >= 0) {
          entries.splice(i, 1);
          sorted = null;
        }
      };
    },
  };
}
