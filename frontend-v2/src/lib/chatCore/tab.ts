/**
 * Which tab this is, and which others are open. A draft belongs to its tab; a
 * tab that is gone leaves its draft to the next one.
 *
 * The name lives in the session storage, so a reload keeps it. A lock held for
 * the tab's whole life says that it is open: the browser lets go of it however
 * the tab ends, also when it crashes. A duplicated tab starts with the same
 * name; it finds the lock taken and gives itself a new one.
 */
const KEY = "chat.tab";
const LOCK = "chat.tab.";

const fresh = () => Math.random().toString(36).slice(2, 10);

export interface Tab {
  /** Right at once; can change once, when `settled` finds the name taken. */
  name(): string;
  settled: Promise<void>;
  /** The names of the tabs that are open now; `null` = this browser cannot say. */
  open(): Promise<Set<string> | null>;
}

function thisTab(): Tab {
  let name = fresh();
  const store = (next?: string): string | null => {
    try {
      if (next) window.sessionStorage.setItem(KEY, next);
      return window.sessionStorage.getItem(KEY);
    } catch {
      return null; // no storage: a name for as long as the page lives
    }
  };
  name = store() ?? store(name) ?? name;
  const locks = typeof navigator === "undefined" ? undefined : navigator.locks;
  const hold = (free: () => void, taken: () => void) =>
    void locks!.request(LOCK + name, { ifAvailable: true }, (lock) => {
      if (!lock) return taken();
      free();
      return new Promise<never>(() => {});
    }).catch(free);
  const settled = !locks
    ? Promise.resolve()
    : new Promise<void>((done) => hold(done, () => {
        name = fresh();
        store(name);
        hold(done, done);
      }));
  return {
    name: () => name,
    settled,
    open: async () => {
      if (!locks) return null;
      const { held = [] } = await locks.query();
      return new Set(held.flatMap((l) => (l.name?.startsWith(LOCK) ? [l.name.slice(LOCK.length)] : [])));
    },
  };
}

let tab: Tab | null = null;
export const currentTab = (): Tab => (tab ??= thisTab());
