/**
 * Where the app opens (ADR-102, amended 24.12.2026).
 *
 * Opened anew, the app shows the chat list (`/chats`) — with one exception:
 * when this device left a page of the app less than `RESTORE_MS` ago, that
 * page comes back. The page is remembered in a cookie on every route change
 * and when the app goes to the background (AppShell), so the server can
 * answer the start address (`/`, which installed icons keep as their start)
 * with the right page straight away: no page in between, no frame of the list.
 *
 * Limit: iOS does not tell a web app why it was ended. A person who swiped
 * the app away and opens it again within the 30 minutes also gets the last
 * page back, exactly like an app the system ended in the background — the
 * two cannot be told apart. A living app is never touched: this runs only
 * on a fresh load of the start address.
 *
 * No "use client": the middleware reads it too.
 */
export const CHATS_HREF = "/chats";

/** How long a left page is brought back. One constant: the cookie's own
 *  lifetime and the server's check both use it. */
export const RESTORE_MS = 30 * 60_000;

export const LAST_PAGE_COOKIE = "mc_last_page";

/** Pages a start never brings back: signing in, first setup, the start. */
const NEVER = new Set(["/", "/login", "/setup"]);
/** Markers that are a step, not a place: the entry marker and a search hit's
 *  jump are dropped; a draft (`new`, `pick`) is not brought back at all. */
const DROPPED = ["enter", "msg"];
const DRAFT = ["new", "pick"];

/** The address a start may bring back, cleaned — or null. Only a path of
 *  this app (one leading slash), never another origin. */
export function restorable(url: string): string | null {
  if (!url.startsWith("/") || url.startsWith("//") || url.startsWith("/\\")) return null;
  let parsed: URL;
  try {
    parsed = new URL(url, "http://app.invalid");
  } catch {
    return null;
  }
  if (parsed.origin !== "http://app.invalid") return null;
  const path = parsed.pathname.replace(/\/+$/, "") || "/";
  if (NEVER.has(path)) return null;
  if (DRAFT.some((k) => parsed.searchParams.has(k))) return null;
  for (const k of DROPPED) parsed.searchParams.delete(k);
  const query = parsed.searchParams.toString();
  return `${path}${query ? `?${query}` : ""}`;
}

/** The cookie's value: when, then which address. */
export function lastPageCookie(url: string, at: number): string {
  return `${at}|${encodeURIComponent(url)}`;
}

/** Where a fresh start goes: the remembered page while it is fresh, else the list. */
export function startTarget(cookie: string | undefined, now: number): string {
  if (!cookie) return CHATS_HREF;
  const bar = cookie.indexOf("|");
  const at = Number(cookie.slice(0, bar));
  if (bar < 1 || !Number.isFinite(at)) return CHATS_HREF;
  const age = now - at;
  if (age < 0 || age >= RESTORE_MS) return CHATS_HREF;
  // As written (encoded), or already decoded by a cookie parser on the way.
  const raw = cookie.slice(bar + 1);
  let url: string;
  try {
    url = raw.startsWith("/") ? raw : decodeURIComponent(raw);
  } catch {
    return CHATS_HREF;
  }
  return restorable(url) ?? CHATS_HREF;
}

/** Browser: remember the page on screen (or forget, for a page a start
 *  never brings back — the draft must not lead back to the page before it). */
export function rememberPage(url: string, now: number = Date.now()): void {
  const keep = restorable(url);
  const life = keep ? Math.round(RESTORE_MS / 1000) : 0;
  // Digits, "|" and an encoded address: all allowed in a cookie as they are.
  const value = keep ? lastPageCookie(keep, now) : "";
  document.cookie = `${LAST_PAGE_COOKIE}=${value}; path=/; max-age=${life}; samesite=lax`;
}
