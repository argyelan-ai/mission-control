/**
 * The facts of a chat's box (chatBox.ts): box name, speed and the one model
 * chain. They used to fill the line under the composer; the operator removed
 * that line (29.11.2026) — the model is in the composer chip, the box in its
 * tooltip, the speed in the subline under the title.
 */
import { describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const apiMock = vi.hoisted(() => ({
  runtimes: [] as unknown[],
  pulse: { points: [], now_tps: 41.4, idle_seconds: 0, available: true } as unknown,
}));
vi.mock("@/lib/api", () => ({
  api: {
    runtimes: { listRows: vi.fn(async () => ({ runtimes: apiMock.runtimes })) },
    hosts: { pulse: vi.fn(async () => apiMock.pulse) },
  },
}));

import { boxLabel, chatModelId, lastTps, liveTps, shortModelName, useChatBox } from "./chatBox";

const RUNTIME = {
  id: "rt-1",
  model_identifier: "qwen3.8-27b",
  host: { id: "h-1", slug: "box-a", display_name: "Box A" },
  member_hosts: [
    { host_id: "h-1", slug: "box-a", display_name: "Box A", role: "head", node_rank: 0 },
    { host_id: "h-2", slug: "box-b", display_name: "Box B", role: "worker", node_rank: 1 },
  ],
};

describe("boxLabel / liveTps", () => {
  it("names the head box and its duo members once each", () => {
    expect(boxLabel(RUNTIME as never)).toBe("Box A + Box B");
    expect(boxLabel({ host: null, member_hosts: [] } as never)).toBeNull();
  });

  it("gives tok/s only while streaming and only when the box measures it", () => {
    const pulse = { points: [], now_tps: 41.4, idle_seconds: 0, available: true };
    expect(liveTps(pulse, true)).toBe(41);
    expect(liveTps(pulse, false)).toBeNull();
    expect(liveTps({ ...pulse, available: false }, true)).toBeNull();
    expect(liveTps({ ...pulse, now_tps: 0 }, true)).toBeNull();
    expect(liveTps(undefined, true)).toBeNull();
  });

  it("at rest: the newest point the box measured above zero", () => {
    const pulse = { points: [{ t: 1, tps: 38.6 }, { t: 2, tps: 41.2 }, { t: 3, tps: 0 }], now_tps: 0, idle_seconds: 40, available: true };
    expect(lastTps(pulse)).toBe(41);
    expect(lastTps({ ...pulse, points: [] })).toBeNull();
    expect(lastTps({ ...pulse, available: false })).toBeNull();
  });
});

describe("useChatBox", () => {
  const wrapper = ({ children }: { children: React.ReactNode }) => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
  };

  it("reads box and model from the runtime row and the live tok/s from the box's pulse", async () => {
    apiMock.runtimes = [RUNTIME];
    apiMock.pulse = { points: [], now_tps: 41.4, idle_seconds: 0, available: true };
    const { result } = renderHook(() => useChatBox("rt-1", true), { wrapper });
    await waitFor(() => expect(result.current.tps).toBe(41));
    expect(result.current).toEqual({ box: "Box A + Box B", runtimeModel: "qwen3.8-27b", tps: 41, live: true });
  });

  it("at rest it still gives the box's last measured speed, not marked live", async () => {
    apiMock.runtimes = [RUNTIME];
    apiMock.pulse = { points: [{ t: 1, tps: 39.7 }], now_tps: 0, idle_seconds: 300, available: true };
    const { result } = renderHook(() => useChatBox("rt-1", false), { wrapper });
    await waitFor(() => expect(result.current.tps).toBe(40));
    expect(result.current.live).toBe(false);
  });

  it("a cloud runtime has no box and no speed (K3)", async () => {
    apiMock.runtimes = [{ id: "rt-c", model_identifier: "claude-opus-5", host: null, member_hosts: [] }];
    const { result } = renderHook(() => useChatBox("rt-c", true), { wrapper });
    await waitFor(() => expect(result.current.runtimeModel).toBe("claude-opus-5"));
    expect(result.current.box).toBeNull();
    expect(result.current.tps).toBeNull();
  });

  it("steps aside outside a query client instead of throwing", () => {
    const { result } = renderHook(() => useChatBox("rt-1", true));
    expect(result.current).toEqual({ box: null, runtimeModel: null, tps: null, live: false });
  });
});

describe("chatModelId — one chain for every place that names the model", () => {
  it("the running session wins: usage, then the CLI's own settings", () => {
    expect(chatModelId({ usageModel: "a", capabilitiesModel: "b", chatModel: "c", agentModel: "d", runtimeModel: "e" })).toBe("a");
    expect(chatModelId({ capabilitiesModel: "b", chatModel: "c", agentModel: "d" })).toBe("b");
  });

  it("without session facts (a further chat): the chat's record row, then the agent, then the runtime", () => {
    expect(chatModelId({ usageModel: null, capabilitiesModel: null, chatModel: "GLM-5.3-Flash-EXL3", agentModel: "other" })).toBe("GLM-5.3-Flash-EXL3");
    expect(chatModelId({ agentModel: "d", runtimeModel: "e" })).toBe("d");
    expect(chatModelId({ agentModel: " ", runtimeModel: "e" })).toBe("e");
    expect(chatModelId({})).toBeNull();
  });
});

describe("shortModelName (user test 21.11.)", () => {
  it("drops provider paths and the custom: prefix", () => {
    expect(shortModelName("mc-openai/DeepSeek-V4.1-Flash-1017")).toBe("DeepSeek-V4.1-Flash-1017");
    expect(shortModelName("custom:openai/qwen3.8-27b")).toBe("qwen3.8-27b");
    expect(shortModelName("claude-opus-5")).toBe("claude-opus-5");
  });

  it("keeps the model's identity: family name and version or build tag stay (critic 21.11.)", () => {
    // A numeric tail is a version as often as a build date; the family name
    // is what tells two "V3"s apart. The chip is the only place the model
    // is named, so nothing that tells models apart may go.
    expect(shortModelName("Mistral-Large-2411")).toBe("Mistral-Large-2411");
    expect(shortModelName("deepseek-r1-0528")).toBe("deepseek-r1-0528");
    expect(shortModelName("Kimi-K2-0905")).toBe("Kimi-K2-0905");
    expect(shortModelName("Qwen-V3")).toBe("Qwen-V3");
  });

  it("a label with spaces around a slash is a name, not a provider path", () => {
    expect(shortModelName("GPT-5.1 / codex")).toBe("GPT-5.1 / codex");
  });

  it("a catalogue display name wins", () => {
    expect(shortModelName("custom:anthropic/claude-opus-5", "Opus 5")).toBe("Opus 5");
  });

  it("nothing in, nothing out — never an empty string the caller's ?? would keep", () => {
    expect(shortModelName(null)).toBeNull();
    expect(shortModelName("  ")).toBeNull();
    expect(shortModelName("custom:")).toBeNull();
    expect(shortModelName("mc-openai/")).toBeNull();
  });
});
