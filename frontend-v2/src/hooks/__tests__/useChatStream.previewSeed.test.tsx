/** Hook-level probe (review 4ec932ff): preview rows wait for the seed.
 *
 *  Fix 1 of the PR (#595, "flickers extremely on opening"): before the history
 *  is seeded, a preview arriving via `chat_event` does NOT go
 *  into the reducer immediately — it waits in the live buffer and is only played
 *  with the seed (seedSequence then decides over life and death).
 *
 *  The contract test in useChatStream.test.ts ("preview waits for the seed")
 *  only checks seedSequence; this file checks the buffer rule in the hook
 *  itself (MockEventSource pattern as in useTerminalRemountSignal.test.tsx). */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { renderHook, act, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useChatStream } from "../useChatStream";
import type { ChatEvent } from "@/lib/chatTypes";

// Stream auth: each (re)connect fetches a single-use ticket (lib/streamTicket.ts).
// Stubbed here — this test is about the stream, not the ticket round-trip.
vi.mock("@/lib/streamTicket", () => ({
  withStreamTicket: async (url: string) => `${url}${url.includes("?") ? "&" : "?"}ticket=test-ticket`,
}));

const { promise: historyPromise, resolve: resolveHistory } =
  Promise.withResolvers<unknown>();

vi.mock("@/lib/api", () => ({
  getToken: vi.fn(() => "test-token"),
  api: {
    chat: {
      history: vi.fn(() => historyPromise),
      streamUrl: vi.fn(() => "/api/v1/agents/a1/stream"),
    },
  },
}));

class MockEventSource {
  static instances: MockEventSource[] = [];
  listeners: Record<string, ((e: MessageEvent) => void)[]> = {};
  onmessage: ((e: MessageEvent) => void) | null = null;

  constructor(url: string) {
    void url;
    MockEventSource.instances.push(this);
  }

  addEventListener(type: string, fn: (e: MessageEvent) => void) {
    (this.listeners[type] ??= []).push(fn);
  }

  removeEventListener(type: string, fn: (e: MessageEvent) => void) {
    this.listeners[type] = (this.listeners[type] ?? []).filter((f) => f !== fn);
  }

  fire(type: string, data: unknown) {
    const evt = new MessageEvent(type, { data: JSON.stringify(data) });
    if (type === "message" && this.onmessage) this.onmessage(evt);
    (this.listeners[type] ?? []).forEach((f) => f(evt));
  }

  close() {}
}

function chatEvent(ev: Partial<ChatEvent> & { kind: ChatEvent["kind"] }): ChatEvent {
  return { uuid: null, ts: "2026-08-15T00:00:00Z", ...ev } as ChatEvent;
}

function wrapper({ children }: { children: React.ReactNode }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

describe("useChatStream — preview waits for the seed (no flicker on opening)", () => {
  let originalES: typeof EventSource;

  beforeEach(() => {
    MockEventSource.instances = [];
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
  });

  afterEach(() => {
    (globalThis as unknown as { EventSource: typeof EventSource }).EventSource = originalES;
  });

  function fireChatEvent(payload: unknown) {
    const es = MockEventSource.instances.at(-1);
    expect(es, "EventSource must be connected").toBeTruthy();
    act(() => es!.fire("chat_event", payload));
  }

  it("a preview before the seed does NOT appear immediately — it waits for the history", async () => {
    const { result } = renderHook(() => useChatStream("a1"), { wrapper });

    await waitFor(() => expect(MockEventSource.instances.length).toBe(1));

    fireChatEvent(
      chatEvent({ kind: "preview", ts: "2026-08-15T00:00:01Z", text: "lebt", source: "acp" }),
    );

    // Before the seed: nothing in the preview tray — the initial build stays calm.
    expect(result.current.preview).toBeNull();

    // History arrived: seed decides (no assistant message in the
    // history — the preview may live).
    act(() =>
      resolveHistory({
        session: { sessionId: "s1" },
        events: [],
        hasMore: false,
        capabilities: null,
        subagentRuns: [],
      }),
    );
    await waitFor(() => expect(result.current.preview?.text).toBe("lebt"));
  });

  it("after the seed a live preview reaches the reducer immediately (preview grows along)", async () => {
    const { result } = renderHook(() => useChatStream("a1"), { wrapper });
    await waitFor(() => expect(MockEventSource.instances.length).toBe(1));

    act(() =>
      resolveHistory({
        session: { sessionId: "s1" },
        events: [],
        hasMore: false,
        capabilities: null,
        subagentRuns: [],
      }),
    );
    await waitFor(() => expect(result.current.loading).toBe(false));

    fireChatEvent(
      chatEvent({ kind: "preview", ts: "2026-08-15T00:00:02Z", text: "zeile 1", source: "acp" }),
    );
    expect(result.current.preview?.text).toBe("zeile 1");

    fireChatEvent(
      chatEvent({
        kind: "preview",
        ts: "2026-08-15T00:00:03Z",
        text: "zeile 1\nzeile 2",
        source: "acp",
      }),
    );
    expect(result.current.preview?.text).toBe("zeile 1\nzeile 2");
  });
});
