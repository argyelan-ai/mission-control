import { useEffect, useState } from "react";
/**
 * Chat history on the phone — back from an open chat lands on the chats list.
 *
 * The phone's edge swipe is the browser's history back, so the list has to be
 * the history entry directly behind every open chat:
 *
 * - A link that opens a chat from anywhere else carries `enter=1`
 *   (`chatEntryHref`). The sessions page turns that one entry into two —
 *   the list, then the chat — and drops the marker on the way. Entries the
 *   browser comes back to later (back/forward, reload) never carry it, so
 *   they are never doubled.
 * - Opening a chat from the list pushes the chat's URL on top of the list.
 *
 * Desktop shows list and chat side by side; it keeps one entry per link.
 *
 * On the phone that list entry shows as the chat drawer over the chat (the
 * same drawer as the header's sidebar icon, lib/chatDrawerStore.ts), not
 * the old full-screen list; dismissing it goes forward to the chat again.
 */

export type ChatKind = "agent" | "group" | "head";

/** Marker on links that open a chat from outside the chats list. */
export const CHAT_ENTRY_PARAM = "enter";

/** URL of one chat on the sessions page, as it sits in history. */
export function chatUrl(kind: ChatKind, id: string): string {
  return `/sessions?${kind}=${encodeURIComponent(id)}`;
}

/** Link that opens one chat from outside the chats list. */
export function chatEntryHref(kind: ChatKind, id: string): string {
  return `${chatUrl(kind, id)}&${CHAT_ENTRY_PARAM}=1`;
}

/** Below Tailwind's `md` the sessions page is a list/chat stack. */
export function isPhoneViewport(): boolean {
  try {
    return window.matchMedia("(max-width: 767px)").matches;
  } catch {
    return false;
  }
}

/** `isPhoneViewport()` that follows rotation and window resizes. */
export function usePhoneViewport(): boolean {
  const [phone, setPhone] = useState(false);
  useEffect(() => {
    setPhone(isPhoneViewport());
    let mq: MediaQueryList | null = null;
    try {
      mq = window.matchMedia("(max-width: 767px)");
    } catch {
      return;
    }
    const onChange = () => setPhone(isPhoneViewport());
    mq?.addEventListener?.("change", onChange);
    return () => mq?.removeEventListener?.("change", onChange);
  }, []);
  return phone;
}

let directLoadTaken = false;

/**
 * True once per document, and only if this document was loaded straight at
 * the current URL (typed, bookmarked, opened from outside the app) — such a
 * chat link cannot carry the marker, yet nothing of the app is behind it.
 * A reload or a back/forward load is not a direct load: its history is
 * already in place.
 */
export function takeDirectLoad(): boolean {
  if (directLoadTaken) return false;
  directLoadTaken = true;
  try {
    const nav = performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined;
    return nav?.type === "navigate" && nav.name === window.location.href;
  } catch {
    return false;
  }
}

/* ── Where the app was before (the new chat view, `/chat`) ──
 * `/chat` is a page of its own: it cannot see the sessions page's history
 * steps. The last two routes the app showed tell it whether the chats list is
 * the entry right behind it (opened from the list) or not (a notification,
 * /home's drawer, a typed address). Pages note themselves (AppShell by path,
 * the sessions page and `/chat` with their query). */
const routes: string[] = [];

export function noteRoute(url: string): void {
  if (routes[routes.length - 1] === url) return;
  routes.push(url);
  if (routes.length > 2) routes.shift();
}

/** The route before the current one was the chats list (the sessions page
 *  naming no chat and no draft). */
export function cameFromChatList(): boolean {
  const before = routes.length >= 2 ? routes[routes.length - 2] : null;
  if (!before) return false;
  const url = new URL(before, "http://app.invalid");
  return url.pathname === "/sessions" && !["agent", "group", "head", "new", "pick"].some((k) => url.searchParams.has(k));
}

/** Runs `then` once the address shows `path`. The app router drops a
 *  navigation that a second one overtakes before it lands, and a push to the
 *  address that is still current becomes a replace: the list put in beneath
 *  a chat (replace, then push) would be lost, so the push waits for the
 *  replace to land. It waits only while the address is still where it
 *  started: once the person is anywhere else, nothing is pushed over what
 *  they opened. Gives up after `limit` ms (the list then stays). */
export function whenAt(path: string, then: () => void, limit = 5000): void {
  const until = Date.now() + limit;
  const from = window.location.pathname;
  const look = () => {
    const now = window.location.pathname;
    if (now === path) then();
    else if (now === from && Date.now() < until) setTimeout(look, 30);
  };
  look();
}
