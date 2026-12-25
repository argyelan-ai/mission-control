import { useEffect, useState } from "react";
import { CHATS_HREF } from "./appStart";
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
 * The list (`/chats`) is the phone's one overview: every other page stands on
 * it too, so back and the edge swipe always land there (`pageHop`,
 * `leaveForOverview` below).
 */

export type ChatKind = "agent" | "group" | "head";

/** The new chats list (`/chats`) — the start of the app, and on the phone the
 *  page beneath a chat opened from the list or from outside the app, so the
 *  back arrow and the system's edge swipe land on it. A chat opened by a link
 *  from inside the app goes back to the page it came from (`appPageBehind`). */
export { CHATS_HREF };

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

/** Set in this tab's session storage by the first document of the app. */
const APP_IN_TAB = "mc-app-in-tab";

/**
 * True once per document, and only if this document was loaded straight at
 * the current URL (typed, bookmarked, a start that brings back the last
 * page, opened from outside the app) AND nothing of the app is behind it:
 * the first document of the app in this tab. Such a page cannot carry the
 * marker, yet nothing of the app is behind it — the phone puts the chat list
 * there. An address typed while the app is already open in the tab has the
 * app's page behind it (back goes there). A reload or a back/forward load is
 * not a direct load: its history is already in place.
 *
 * Session storage starts empty in a new tab and, as far as the web lets us
 * see, in a web app the system started anew (not verifiable without an iPhone).
 */
export function takeDirectLoad(): boolean {
  if (directLoadTaken) return false;
  directLoadTaken = true;
  let first = true;
  try {
    first = sessionStorage.getItem(APP_IN_TAB) === null;
    sessionStorage.setItem(APP_IN_TAB, "1");
  } catch {
    // No storage: decide by the load alone.
  }
  try {
    const nav = performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined;
    return first && nav?.type === "navigate" && nav.name === window.location.href;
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

/** Did the app show another page before `here` in this document? Then a
 *  link that opens `here` came from inside the app: back goes where the
 *  person came from, and no list is put beneath (the list goes beneath only
 *  when nothing of the app is behind). */
export function appPageBehind(here: string): boolean {
  return routes.some((r) => r !== here);
}

/** Tests only: start as a fresh document (the routes are per document). */
export function forgetRoutes(): void {
  routes.length = 0;
}

/** The current route is about to be REPLACED (the start page opening the
 *  newest chat): it leaves no history entry, so it is no page behind the next
 *  one. Without this the chat's back went a step back into nothing. */
export function dropRoute(url: string): void {
  if (routes[routes.length - 1] === url) routes.pop();
}

/* ── Pages stand on the overview ──
 * On the phone every page's back arrow and the system's edge swipe lead to
 * the overview (`/chats`). The edge swipe is the browser's back, so the entry
 * beneath a page must be the overview: a link from one page to another page
 * takes the place of the page it leaves instead of piling up on it
 * (components/layout/usePageHops.ts). A step into the same page (a detail)
 * and a chat are pushed: back returns to the page, then to the overview. */

/** Addresses that are a chat, not a page (their own back rules above). */
const CHAT_PATHS = new Set(["/chat", "/sessions", "/conversation"]);

const ORIGIN = "http://app.invalid";

/** How a link from `from` to `to` moves on the phone. */
export function pageHop(from: string, to: string): "push" | "replace" | "overview" {
  let a: URL;
  let b: URL;
  try {
    a = new URL(from, ORIGIN);
    b = new URL(to, ORIGIN);
  } catch {
    return "push";
  }
  if (b.origin !== ORIGIN || a.pathname === CHATS_HREF) return "push";
  if (b.pathname === CHATS_HREF) return "overview";
  if (CHAT_PATHS.has(b.pathname)) return "push";
  const section = (path: string) => path.split("/")[1] ?? "";
  return section(a.pathname) === section(b.pathname) ? "push" : "replace";
}

/** This document came back to history already in place (a reload, back or
 *  forward into it): the entries beneath it are the app's. */
function historyInPlace(): boolean {
  try {
    const nav = performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined;
    return (nav?.type === "reload" || nav?.type === "back_forward") && window.history.length > 1;
  } catch {
    return false;
  }
}

/** The back arrow of a page: pop to the overview beneath, never push a second
 *  copy of it. With nothing of the app beneath, the overview takes the page's
 *  place. */
export function leaveForOverview(router: { back: () => void; replace: (href: string, opts?: { scroll?: boolean }) => void }, here: string): void {
  if (appPageBehind(here) || historyInPlace()) router.back();
  else router.replace(CHATS_HREF, { scroll: false });
}

/** Step to a page from inside the app: on the phone by `pageHop` (a step to
 *  another page replaces it, the overview pops back to it, a chat is pushed),
 *  on the desktop everything is pushed. */
export function hopTo(
  router: { push: (href: string) => void; replace: (href: string, opts?: { scroll?: boolean }) => void; back: () => void },
  target: string,
): void {
  if (!isPhoneViewport()) {
    router.push(target);
    return;
  }
  const from = `${window.location.pathname}${window.location.search}`;
  const hop = pageHop(from, target);
  if (hop === "replace") router.replace(target);
  else if (hop === "overview") leaveForOverview(router, from);
  else router.push(target);
}

/** The route before the current one was the chats list (the sessions page
 *  naming no chat and no draft). */
export function cameFromChatList(): boolean {
  const before = routes.length >= 2 ? routes[routes.length - 2] : null;
  if (!before) return false;
  const url = new URL(before, "http://app.invalid");
  if (url.pathname === CHATS_HREF) return true;
  return url.pathname === "/sessions" && !["agent", "group", "head", "new", "pick"].some((k) => url.searchParams.has(k));
}

/* ── The list beneath a page, written without showing it ──
 * A page entered from outside (a link with the marker, a typed address, a
 * start that brings back the last page) must have the chat list behind it on
 * the phone, or back and the edge swipe leave the app. Navigating to the list
 * and then to the page showed the list for a moment (a jump). Instead the
 * current history entry becomes the list's address without the router seeing
 * it, and the page goes on top again: nothing renders. The list entry is
 * marked; when back lands on it, the listener below keeps the router from
 * restoring the page's tree under the list's address and asks the app to show
 * the list (AppShell `useListBehind`). */
export const LIST_BEHIND = "__mcListBehind";

const listWanted = new Set<() => void>();

/** The app shows the list when back lands on a list written by `standOnList`. */
export function onListBehind(show: () => void): () => void {
  listWanted.add(show);
  return () => listWanted.delete(show);
}

/** On the phone, put the chat list beneath the current page (`here` = its
 *  address, without the entry marker). One entry more, no frame of the list. */
let stood: { here: string; length: number } | null = null;

export function standOnList(here: string): void {
  // Once per arrival: the shell and a chat page may both settle the same
  // direct load (the page mounts a commit later) — a second list would make
  // back stop twice.
  if (stood && stood.here === here && stood.length === window.history.length) return;
  const state = (window.history.state ?? {}) as Record<string, unknown>;
  // With the router's marker Next's patched replaceState passes the entry
  // through untouched: the router keeps showing the page.
  window.history.replaceState({ ...state, __NA: true, [LIST_BEHIND]: true }, "", CHATS_HREF);
  // Without it Next copies its own state onto the new entry and takes the
  // address (`here` may have lost the marker): the same page, no navigation.
  window.history.pushState({}, "", here);
  stood = { here, length: window.history.length };
  noteRoute(CHATS_HREF);
  noteRoute(here);
}

if (typeof window !== "undefined") {
  // Registered when this module loads, before the router's own listener, and
  // in the capture phase: it runs first, and the router never restores the
  // page's tree under the list's address.
  window.addEventListener(
    "popstate",
    (event) => {
      if (!(event.state as Record<string, unknown> | null)?.[LIST_BEHIND]) return;
      event.stopImmediatePropagation();
      if (listWanted.size === 0) window.location.replace(CHATS_HREF);
      else listWanted.forEach((show) => show());
    },
    { capture: true },
  );
}
