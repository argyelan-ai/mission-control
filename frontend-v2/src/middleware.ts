import { NextResponse, type NextRequest } from "next/server";
import { CHATS_HREF, LAST_PAGE_COOKIE, startTarget } from "@/lib/appStart";

/**
 * The start addresses, answered on the server (ADR-102, amended 24.12.2026):
 * the person sees the page they land on and nothing before it, and the
 * history holds one entry.
 *
 * - `/` — the start (installed icons keep it as their start): the chat list,
 *   or the page this device left less than 30 minutes ago (lib/appStart.ts).
 *   A link to `/` inside the living app (a router request) is no start: the list.
 * - `/sessions` naming nothing — the old start and old bookmarks: the list.
 *   With any parameter (a chat, the draft) the page itself answers.
 */
export function middleware(request: NextRequest): NextResponse | undefined {
  const { pathname, searchParams } = request.nextUrl;
  // The router's own cache key is no parameter of the page.
  const named = [...searchParams.keys()].some((k) => k !== "_rsc");
  if (pathname === "/sessions" && named) return undefined;
  const fromRouter = request.headers.has("rsc") || request.headers.has("next-router-state-tree");
  const to = pathname === "/" && !fromRouter ? startTarget(request.cookies.get(LAST_PAGE_COOKIE)?.value, Date.now()) : CHATS_HREF;
  return NextResponse.redirect(new URL(to, request.url), 307);
}

export const config = { matcher: ["/", "/sessions"] };
