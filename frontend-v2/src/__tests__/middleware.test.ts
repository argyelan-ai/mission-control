// @vitest-environment node
/** The start addresses answer on the server: no page in between (ADR-102, amended 24.12.2026). */
import { describe, expect, it } from "vitest";
import { NextRequest } from "next/server";
import { middleware } from "../middleware";
import { LAST_PAGE_COOKIE, lastPageCookie } from "@/lib/appStart";

const req = (path: string, init: { cookie?: string; rsc?: boolean } = {}) =>
  new NextRequest(new URL(path, "http://app.test"), {
    headers: {
      ...(init.cookie ? { cookie: `${LAST_PAGE_COOKIE}=${init.cookie}` } : {}),
      ...(init.rsc ? { rsc: "1" } : {}),
    },
  });
const target = (res: Response | undefined) => (res?.headers.get("location") ? new URL(res.headers.get("location")!).pathname + new URL(res.headers.get("location")!).search : null);

describe("middleware — the start", () => {
  it("/ opens the chat list in one answer", () => {
    const res = middleware(req("/"));
    expect(res?.status).toBe(307);
    expect(target(res)).toBe("/chats");
  });

  it("/ brings back a page left less than 30 minutes ago", () => {
    expect(target(middleware(req("/", { cookie: lastPageCookie("/chat?id=c1", Date.now() - 60_000) })))).toBe("/chat?id=c1");
  });

  it("a link to / inside the living app is no start: the list, never the remembered page", () => {
    expect(target(middleware(req("/?_rsc=x1", { rsc: true, cookie: lastPageCookie("/runtimes", Date.now()) })))).toBe("/chats");
  });

  it("/sessions without a chat is the list, with a chat it is left alone", () => {
    expect(target(middleware(req("/sessions")))).toBe("/chats");
    expect(target(middleware(req("/sessions?_rsc=ab", { rsc: true })))).toBe("/chats");
    expect(middleware(req("/sessions?agent=a1"))).toBeUndefined();
    expect(middleware(req("/sessions?new=1"))).toBeUndefined();
  });
});
