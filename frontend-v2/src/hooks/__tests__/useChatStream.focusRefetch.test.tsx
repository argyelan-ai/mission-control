/** The contract of the history query: WHEN is /chat/history reloaded?
 *
 *  Operator finding 2026-09-17/18: "everything reloads". Measuring on the
 *  real path (SessionsPage → ChatView → useChatStream) showed five fetches
 *  per session, two of them pure focus refetches without any interaction — the
 *  query inherited the global defaults from providers.tsx (staleTime 5 s,
 *  refetchOnWindowFocus true) and carried the WHOLE history.
 *
 *  So exactly two things are checked, on the real path (real
 *  useChatStream hook, real useSSE, real QueryClient — no replica):
 *    1. A real focus change does NOT reload, even if the query is
 *       long stale. (The QueryClient below deliberately sets
 *       `staleTime: 0` for that — sharper than the 5 s from providers.tsx: if even
 *       an instantly stale query holds still on focus, the real one
 *       certainly does.)
 *    2. A REAL rebuild of the live stream reloads exactly ONCE — that
 *       is the only reason that justifies it (the tailer joins at the
 *       end of the file and does not replay what was missed), and the first mount
 *       must not trigger it.
 *
 *  MockEventSource pattern as in useTerminalRemountSignal.test.tsx. */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { renderHook, waitFor, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useChatStream } from "../useChatStream";

// Stream auth: each (re)connect fetches a single-use ticket (lib/streamTicket.ts).
// Stubbed here — this test is about the stream, not the ticket round-trip.
vi.mock("@/lib/streamTicket", () => ({
  withStreamTicket: async (url: string) => `${url}${url.includes("?") ? "&" : "?"}ticket=test-ticket`,
}));

const mocks = vi.hoisted(() => ({
  history: vi.fn(async (agentId: string) => ({
    events: [],
    session: { sessionId: `sess-${agentId}`, live: true, startedAt: null },
    hasMore: false,
    subagentRuns: [],
    capabilities: null,
  })),
}));

vi.mock("@/lib/api", () => ({
  getToken: vi.fn(() => "test-token"),
  api: {
    chat: {
      history: mocks.history,
      streamUrl: vi.fn((agentId: string) => `/api/v1/agents/${agentId}/chat/stream`),
    },
  },
}));

class MockEventSource {
  static CLOSED = 2;
  static OPEN = 1;
  static CONNECTING = 0;
  static instances: MockEventSource[] = [];
  url: string;
  readyState = MockEventSource.OPEN;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;

  constructor(url: string) {
    this.url = url;
    MockEventSource.instances.push(this);
  }

  addEventListener() {}
  removeEventListener() {}

  close() {
    this.readyState = MockEventSource.CLOSED;
  }

  /** Models the iOS case: the connection is dead without the browser
   *  rebuilding it — exactly what useSSE's backoff has to catch. */
  kill() {
    this.readyState = MockEventSource.CLOSED;
    this.onerror?.(new Event("error"));
  }
}

function wrapper({ children }: { children: React.ReactNode }) {
  // Absichtlich sofort veraltet: siehe Dateikommentar (1).
  const client = new QueryClient({
    defaultOptions: {
      queries: { staleTime: 0, gcTime: 5 * 60_000, refetchOnWindowFocus: true, retry: 0 },
    },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

/** A real focus change: TanStack's focusManager listens on `window` and
 *  only reports the CHANGE to visible, so first hide, then show. */
function refocus() {
  Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
  window.dispatchEvent(new Event("visibilitychange"));
  Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
  window.dispatchEvent(new Event("visibilitychange"));
}

function sleep(ms: number) {
  const { promise, resolve } = Promise.withResolvers<void>();
  setTimeout(resolve, ms);
  return promise;
}

describe("useChatStream — history fetch only on a real trigger", () => {
  let originalES: typeof EventSource;

  beforeEach(() => {
    MockEventSource.instances = [];
    mocks.history.mockClear();
    originalES = globalThis.EventSource;
    (globalThis as unknown as { EventSource: typeof EventSource }).EventSource =
      MockEventSource as unknown as typeof EventSource;
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      value: {
        getItem: () => "test-token",
        setItem: () => {},
        removeItem: () => {},
        clear: () => {},
        length: 0,
        key: () => null,
      },
    });
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
  });

  afterEach(() => {
    (globalThis as unknown as { EventSource: typeof EventSource }).EventSource = originalES;
  });

  it("does NOT reload on focus change, even if the query is stale", async () => {
    renderHook(() => useChatStream("a1"), { wrapper });

    await waitFor(() => expect(mocks.history).toHaveBeenCalledTimes(1));
    // The stream opens after its ticket fetch resolved (async).
    await waitFor(() => expect(MockEventSource.instances.length).toBe(1));

    refocus();
    refocus();
    await sleep(150);

    expect(mocks.history).toHaveBeenCalledTimes(1);
    // And the focus did not open a second stream either.
    expect(MockEventSource.instances.length).toBe(1);
  });

  it("reloads exactly once after a real stream rebuild", async () => {
    renderHook(() => useChatStream("a1"), { wrapper });

    await waitFor(() => expect(mocks.history).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(MockEventSource.instances.length).toBe(1));
    const first = MockEventSource.instances.at(-1)!;
    expect(first).toBeTruthy();

    // The first mount alone must NOT trigger the refetch.
    await sleep(50);
    expect(mocks.history).toHaveBeenCalledTimes(1);

    // Verbindung stirbt (iOS/Hintergrund) → Backoff-Timer → neuer Strom.
    act(() => first.kill());
    expect(mocks.history).toHaveBeenCalledTimes(1); // still in backoff

    await waitFor(() => expect(MockEventSource.instances.length).toBe(2), { timeout: 4_000 });
    await waitFor(() => expect(mocks.history).toHaveBeenCalledTimes(2));
    // Exactly once — no second refetch out of the rebuild.
    await sleep(200);
    expect(mocks.history).toHaveBeenCalledTimes(2);
  });

  /* The case that `staleTime: Infinity` otherwise gets permanently wrong: when
        LEAVING an agent its tailer is cleaned up (release cancels the
        task), when coming back it is attached fresh at the END OF THE FILE (acquire) —
        everything written in between never arrives over the stream. Without a fetch
        on re-entry the agent showed its history from BEFORE the switch,
        although a whole conversation has run since.

        The switch is an UNMOUNT: `SessionsPage` hangs `key={selected.id}` on
        ChatView so that an agent switch rebuilds the stream cleanly. Only
        CSS hiding (back button on the phone) leaves the stream standing and
        therefore must not reload either — the focus rule below is for that. */
  it("reloads exactly once when returning to an agent", async () => {
    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: 0, gcTime: 5 * 60_000, refetchOnWindowFocus: true, retry: 0 },
      },
    });
    const own = ({ children }: { children: React.ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );

    const a1 = renderHook(() => useChatStream("a1"), { wrapper: own });
    await waitFor(() => expect(mocks.history).toHaveBeenCalledTimes(1));

    // Switch to another agent: ChatView is torn down and rebuilt.
    a1.unmount();
    const a2 = renderHook(() => useChatStream("a2"), { wrapper: own });
    await waitFor(() => expect(mocks.history).toHaveBeenCalledTimes(2));

    // ... and back. The cache of "a1" still lives (same QueryClient,
    // gcTime 5 min) — that is exactly the point: it must NOT simply be served.
    a2.unmount();
    const a1b = renderHook(() => useChatStream("a1"), { wrapper: own });
    await waitFor(() => expect(mocks.history).toHaveBeenCalledTimes(3));

    // Exactly once per re-entry.
    await sleep(200);
    expect(mocks.history).toHaveBeenCalledTimes(3);
    expect(mocks.history.mock.calls.map((c) => c[0])).toEqual(["a1", "a2", "a1"]);
    a1b.unmount();
  });
});
