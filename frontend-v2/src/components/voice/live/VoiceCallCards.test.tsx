/**
 * ADR-113 PR C — the live call knows its chat, and the compact call bar
 * shows "N cards" in place of "Open chat" (concept §4: no extra element).
 *
 * - The count is read from MC (a number, never a card) for the call's chat
 *   and read again when that chat's content-free signal arrives; a signal
 *   of another chat changes nothing.
 * - 0 cards (every chat today, nothing writes card rows before PR W): the
 *   bar is unchanged — "Open chat".
 * - No chat (chat record off), an error row, or no open link: nothing is
 *   read and no stream is opened.
 * - A call started for a further chat carries that chat to MC and links
 *   back to it.
 */
import { act, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "@/lib/api";
import type { VoiceLiveCall, VoiceLiveEnv } from "./useVoiceLive";
import { INITIAL_VOICE_STATE } from "./voiceLiveCore";
import { VoiceCallCompact, VoiceLiveCallProvider, useVoiceLiveCall } from "./VoiceLiveCall";

vi.mock("@/lib/api", () => ({
  api: { voiceLive: { config: vi.fn(), session: vi.fn(), defaultTarget: vi.fn(), chatCards: vi.fn() } },
  sseUrls: { chatCards: (id: string) => `/api/v1/voice/live/chats/${id}/cards/stream` },
  getToken: () => "t",
}));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }), usePathname: () => "/" }));
vi.mock("@/lib/store", () => ({ useAppStore: () => ({ activeBoardId: null }) }));
vi.mock("@/hooks/useChatStream", () => ({
  useChatStream: () => ({ state: null, events: [], todos: null, loading: false }),
}));
type SseOpts = {
  enabled?: boolean;
  onEvent?: (name: string, data: Record<string, unknown>) => void;
  onReconnect?: () => void;
};
const sse = vi.hoisted(() => ({ calls: [] as { url: string; opts: SseOpts }[] }));
vi.mock("@/lib/sse", () => ({
  useSSE: (url: string, opts: SseOpts = {}) => {
    sse.calls.push({ url, opts });
  },
}));

const chatCards = vi.mocked(api.voiceLive.chatCards);
const config = vi.mocked(api.voiceLive.config);

const CHAT = "chat-own-1";
const OTHER = "chat-other-2";

const call = (over: Partial<VoiceLiveCall> = {}): VoiceLiveCall => ({
  ...INITIAL_VOICE_STATE,
  status: "listening",
  connectedAt: 1_000,
  start: async () => undefined,
  hangUp: () => undefined,
  dismiss: () => undefined,
  toggleMute: () => undefined,
  agentId: "lead-1",
  chatId: CHAT,
  now: () => 2_000,
  ...over,
});
const TARGET = { agentId: "lead-1", agentName: "Chief" };

/** The live subscription the bar holds right now (last render). */
function liveStream() {
  const live = sse.calls.filter((c) => c.opts.enabled && c.url);
  return live[live.length - 1];
}

beforeEach(() => {
  sse.calls = [];
  chatCards.mockReset();
  config.mockReset();
});

describe("the compact bar counts the call's chat's cards", () => {
  it("0 cards: unchanged — 'Open chat', listening on this chat's signal", async () => {
    chatCards.mockResolvedValue({ chat_id: CHAT, count: 0 });
    render(<VoiceCallCompact call={call()} target={TARGET} />);
    await waitFor(() => expect(chatCards).toHaveBeenCalledWith(CHAT));
    const link = screen.getByTestId("voice-compact-open");
    expect(link).toHaveTextContent("Open chat");
    expect(link).not.toHaveAttribute("aria-label");
    expect(liveStream().url).toBe(`/api/v1/voice/live/chats/${CHAT}/cards/stream`);
  });

  it("N cards: the link says so in place of 'Open chat', same target", async () => {
    chatCards.mockResolvedValue({ chat_id: CHAT, count: 2 });
    render(<VoiceCallCompact call={call()} target={TARGET} />);
    const link = await screen.findByText("2 cards");
    expect(link).toHaveAttribute("data-testid", "voice-compact-open");
    expect(link).toHaveAttribute("aria-label", "Open chat, 2 cards");
    expect(link.getAttribute("href")).toBe("/sessions?agent=lead-1&enter=1");
    expect(screen.queryByText("Open chat")).toBeNull();
  });

  it("re-reads on this chat's signal only — another chat's signal changes nothing", async () => {
    chatCards.mockResolvedValueOnce({ chat_id: CHAT, count: 1 });
    render(<VoiceCallCompact call={call()} target={TARGET} />);
    await screen.findByText("1 card");
    const { onEvent } = liveStream().opts;
    await act(async () => {
      onEvent?.("chat_card", { type: "card_added", chat_id: OTHER, event_id: "e1" });
      onEvent?.("ping", {});
    });
    expect(chatCards).toHaveBeenCalledTimes(1);
    chatCards.mockResolvedValueOnce({ chat_id: CHAT, count: 3 });
    await act(async () => {
      liveStream().opts.onEvent?.("chat_card", { type: "card_added", chat_id: CHAT, event_id: "e2" });
    });
    await screen.findByText("3 cards");
    expect(chatCards).toHaveBeenCalledTimes(2);
  });

  it("a reconnect reads again (a missed signal is found by the next read)", async () => {
    chatCards.mockResolvedValue({ chat_id: CHAT, count: 0 });
    render(<VoiceCallCompact call={call()} target={TARGET} />);
    await waitFor(() => expect(chatCards).toHaveBeenCalledTimes(1));
    await act(async () => liveStream().opts.onReconnect?.());
    expect(chatCards).toHaveBeenCalledTimes(2);
  });

  it("a failed read shows nothing extra", async () => {
    chatCards.mockRejectedValue(new Error("404"));
    render(<VoiceCallCompact call={call()} target={TARGET} />);
    await waitFor(() => expect(chatCards).toHaveBeenCalled());
    expect(screen.getByTestId("voice-compact-open")).toHaveTextContent("Open chat");
  });

  it.each([
    ["no chat (record off)", call({ chatId: null }), true],
    ["an error row", call({ status: "error", error: "unavailable" }), true],
    ["no open link (inside another chat's dock is not this case)", call(), false],
  ])("%s: reads nothing, opens no stream", async (_name, c, showOpen) => {
    chatCards.mockResolvedValue({ chat_id: CHAT, count: 5 });
    render(<VoiceCallCompact call={c} target={TARGET} showOpen={showOpen} />);
    await act(async () => undefined);
    expect(chatCards).not.toHaveBeenCalled();
    expect(liveStream()).toBeUndefined();
  });

  it("a call for a further chat links back to that chat", async () => {
    chatCards.mockResolvedValue({ chat_id: OTHER, count: 0 });
    render(<VoiceCallCompact call={call({ chatId: OTHER })} target={{ ...TARGET, chatId: OTHER }} />);
    await waitFor(() => expect(chatCards).toHaveBeenCalledWith(OTHER));
    expect(screen.getByTestId("voice-compact-open").getAttribute("href")).toBe(
      `/sessions?agent=lead-1&chat=${OTHER}&enter=1`,
    );
  });
});

describe("the call knows its chat", () => {
  function env(chatId: string | null) {
    const mintSession = vi.fn(async (agentId: string) => ({
      client_secret: "ek",
      expires_at: 1,
      model: "m",
      voice: "v",
      calls_url: "https://example.invalid/calls",
      agent_name: agentId,
      call_ref: "ref",
      chat_id: chatId,
    }));
    const e: VoiceLiveEnv = {
      isSecureContext: () => true,
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createPeerConnection: () => {
        throw new Error("no webrtc in this test");
      },
      createAudioElement: () => ({ srcObject: null, play: async () => undefined }) as unknown as HTMLAudioElement,
      mintSession,
      postOffer: vi.fn(),
      runTool: vi.fn(),
      progress: vi.fn(),
      now: () => 0,
      setTimeout: () => 0 as unknown as ReturnType<typeof setTimeout>,
      clearTimeout: () => undefined,
    };
    return { env: e, mintSession };
  }

  function Starter({ chatId, seen }: { chatId?: string; seen: (id: string | null) => void }) {
    const ctx = useVoiceLiveCall()!;
    seen(ctx.call.chatId);
    return (
      <button type="button" onClick={() => ctx.startCall({ agentId: "a-1", agentName: "A", chatId })}>
        start
      </button>
    );
  }

  beforeEach(() => {
    config.mockResolvedValue({ enabled: true, model: "m", voice: "v" } as never);
  });

  it("the agent's own chat: MC is asked without a chat and names it", async () => {
    const h = env("own-chat");
    const seen: (string | null)[] = [];
    render(
      <VoiceLiveCallProvider env={h.env} resolveLead={false}>
        <Starter seen={(id) => seen.push(id)} />
      </VoiceLiveCallProvider>,
    );
    await act(async () => screen.getByText("start").click());
    await waitFor(() => expect(h.mintSession).toHaveBeenCalledWith("a-1", "en"));
    await waitFor(() => expect(seen).toContain("own-chat"));
  });

  it("a further chat: the call carries it to MC", async () => {
    const h = env("further-9");
    const seen: (string | null)[] = [];
    render(
      <VoiceLiveCallProvider env={h.env} resolveLead={false}>
        <Starter chatId="further-9" seen={(id) => seen.push(id)} />
      </VoiceLiveCallProvider>,
    );
    await act(async () => screen.getByText("start").click());
    await waitFor(() => expect(h.mintSession).toHaveBeenCalledWith("a-1", "en", "further-9"));
    await waitFor(() => expect(seen).toContain("further-9"));
  });
});
