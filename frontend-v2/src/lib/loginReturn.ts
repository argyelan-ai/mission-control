/** The way back after signing in: `/login?next=<a path of this app>`. */

/** The login page, leading back to where the person is now. */
export function loginHref(): string {
  if (typeof window === "undefined") return "/login";
  const { pathname, search } = window.location;
  return `/login?next=${encodeURIComponent(pathname + search)}`;
}

/** The page asked for, if it is one of this app: a link to the login page must
 *  not be able to send anybody elsewhere. */
export function nextPath(search: string, origin: string): string | null {
  const next = new URLSearchParams(search).get("next");
  if (!next?.startsWith("/")) return null;
  try {
    const url = new URL(next, origin);
    return url.origin === origin && !url.pathname.startsWith("/login") && !url.pathname.startsWith("//") ? url.pathname + url.search : null;
  } catch {
    return null;
  }
}
