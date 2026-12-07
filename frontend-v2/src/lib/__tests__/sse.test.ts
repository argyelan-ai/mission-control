import { describe, it, expect, afterEach, vi } from "vitest";

/**
 * Operator finding 15.09.2026 (phone, 390×430 px): the "Listening" dot in the
 * thread panel and the activity tile of the home page stayed silent, the
 * console showed ERR_CONNECTION_REFUSED on http://localhost:8000 — 144
 * failures in ~7 minutes, because every error triggers a reconnect
 * immediately. Cause: useAgentStream/useActivityStream/useApprovalStream
 * built their URL against a hard-coded localhost fallback instead of against
 * the origin the app is served from. The chat itself survived
 * only because the polling fallback (GET /thread?since_seq=N) steps in.
 *
 * What is checked is the one outwardly visible promise: the URL that ends up in the
 * EventSource.
 *   - without NEXT_PUBLIC_API_URL (deployment case) → same-origin, relative
 *   - with NEXT_PUBLIC_API_URL → exactly this origin
 *
 * Security finding 24.09.2026: the URL used to carry the login JWT as
 * `?token=` and the reverse proxy logged it. The URL now carries a single-use
 * stream ticket, fetched per (re)connect; the JWT only travels in the
 * Authorization header of the ticket POST.
 */

type StreamHook = (
  onEvent: (event: string, data: Record<string, unknown>) => void,
) => void;

const CASES = [
  { hook: "useAgentStream", path: "/api/v1/agents/stream" },
  { hook: "useActivityStream", path: "/api/v1/activity/stream" },
  { hook: "useApprovalStream", path: "/api/v1/approvals/stream" },
] as const;

const ORIGIN = "https://mc.example.test";

class MockEventSource {
  static CLOSED = 2;
  static instances: MockEventSource[] = [];
  url: string;
  readyState = 0;
  onerror: ((e: Event) => void) | null = null;
  onopen: ((e: Event) => void) | null = null;
  constructor(url: string) {
    this.url = url;
    MockEventSource.instances.push(this);
  }
  close() {
    this.readyState = MockEventSource.CLOSED;
  }
  addEventListener() {}
  removeEventListener() {}
}

const JWT = "header.payload.signature";
let ticketCounter = 0;
const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => {
  ticketCounter += 1;
  return new Response(JSON.stringify({ ticket: `tkt-${ticketCounter}`, expires_in: 60 }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
});

const originalApiUrl = process.env.NEXT_PUBLIC_API_URL;

/**
 * Mounts all three stream hooks and returns the URLs of their EventSources.
 *
 * Dynamic import with notice: `BASE_URL`/`sseUrls` are baked in at import from
 * `NEXT_PUBLIC_API_URL`, so the "env set" case can only be reproduced
 * with a fresh module graph. React and the Testing Library
 * come from the same fresh graph — otherwise a ReactDOM renders against
 * hooks of a second React copy ("Invalid hook call").
 */
async function mountStreams(apiUrl: string | undefined): Promise<string[]> {
  vi.resetModules();
  if (apiUrl === undefined) delete process.env.NEXT_PUBLIC_API_URL;
  else process.env.NEXT_PUBLIC_API_URL = apiUrl;

  const [react, testingLibrary, sse] = await Promise.all([
    import("react"),
    import("@testing-library/react"),
    import("@/lib/sse"),
  ]);

  MockEventSource.instances = [];
  vi.stubGlobal("EventSource", MockEventSource);
  fetchMock.mockClear();
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal("localStorage", {
    getItem: () => JWT,
    setItem: () => {},
    removeItem: () => {},
    clear: () => {},
    length: 0,
    key: () => null,
  });

  function Harness() {
    for (const c of CASES) {
      (sse[c.hook] as unknown as StreamHook)(() => {});
    }
    return null;
  }
  testingLibrary.render(react.createElement(Harness));
  // Each stream opens only after its ticket fetch resolved.
  await testingLibrary.waitFor(() =>
    expect(MockEventSource.instances).toHaveLength(CASES.length),
  );
  return MockEventSource.instances.map((es) => es.url);
}

afterEach(() => {
  vi.unstubAllGlobals();
  if (originalApiUrl === undefined) delete process.env.NEXT_PUBLIC_API_URL;
  else process.env.NEXT_PUBLIC_API_URL = originalApiUrl;
});

describe("Stream URLs of the chat SSE", () => {
  it("stays same-origin when no API URL is configured", async () => {
    const urls = await mountStreams(undefined);

    expect(urls).toHaveLength(CASES.length);
    CASES.forEach((c, i) => {
      expect(urls[i].startsWith(`${c.path}?ticket=tkt-`)).toBe(true);
      expect(urls[i]).not.toContain("token=");
      expect(urls[i]).not.toContain(JWT);
      // The 15.09. bug: absolute URL to a foreign host.
      expect(urls[i]).not.toContain("localhost:8000");
      expect(new URL(urls[i], window.location.href).origin).toBe(
        window.location.origin,
      );
    });
  });

  it("uses the configured API origin when set", async () => {
    const urls = await mountStreams(ORIGIN);

    expect(urls).toHaveLength(CASES.length);
    CASES.forEach((c, i) => {
      expect(urls[i].startsWith(`${ORIGIN}${c.path}?ticket=tkt-`)).toBe(true);
      expect(urls[i]).not.toContain(JWT);
    });
  });

  it("fetches one ticket per stream — JWT only in the Authorization header", async () => {
    await mountStreams(ORIGIN);

    expect(fetchMock).toHaveBeenCalledTimes(CASES.length);
    const paths = fetchMock.mock.calls.map(([url, init]) => {
      expect(url).toBe(`${ORIGIN}/api/v1/auth/stream-ticket`);
      expect(init?.method).toBe("POST");
      expect((init?.headers as Record<string, string>).Authorization).toBe(`Bearer ${JWT}`);
      return JSON.parse(String(init?.body)).path;
    });
    expect(paths.sort()).toEqual(CASES.map((c) => c.path).sort());
  });

  it("fetches a NEW ticket on reconnect (tickets are single-use)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await mountStreams(undefined);
      const first = MockEventSource.instances[0];
      const firstTicket = new URL(first.url, window.location.href).searchParams.get("ticket");

      // Stream drops (server restart, spent ticket on a native retry, iOS).
      first.readyState = MockEventSource.CLOSED;
      first.onerror?.(new Event("error"));
      await vi.advanceTimersByTimeAsync(1_100);

      const { waitFor } = await import("@testing-library/react");
      await waitFor(() => expect(MockEventSource.instances.length).toBe(CASES.length + 1));
      const again = MockEventSource.instances.at(-1)!;
      const newTicket = new URL(again.url, window.location.href).searchParams.get("ticket");
      expect(again.url.startsWith(`${CASES[0].path}?ticket=`)).toBe(true);
      expect(newTicket).not.toBe(firstTicket);
      expect(fetchMock).toHaveBeenCalledTimes(CASES.length + 1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("resets the backoff as soon as a stream is open again", async () => {
    // Quiet streams (approvals, schedule, …) only get comment pings, which
    // fire no event. Without a reset on open, every drop would double the
    // delay until it sticks at 30 s.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      await mountStreams(undefined);
      const { waitFor } = await import("@testing-library/react");
      const count = () =>
        MockEventSource.instances.filter((es) => es.url.startsWith(`${CASES[0].path}?`)).length;
      const latest = () =>
        MockEventSource.instances.filter((es) => es.url.startsWith(`${CASES[0].path}?`)).at(-1)!;

      for (let round = 1; round <= 3; round++) {
        const es = latest();
        es.readyState = MockEventSource.CLOSED;
        es.onerror?.(new Event("error"));
        await vi.advanceTimersByTimeAsync(1_100); // base delay only
        await waitFor(() => expect(count()).toBe(1 + round));
        latest().readyState = 1;
        latest().onopen?.(new Event("open"));
      }
    } finally {
      vi.useRealTimers();
    }
  });
});
