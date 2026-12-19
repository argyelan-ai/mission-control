/**
 * A Jarvis call through the real hook (ADR-115 PR 2), with a fake browser:
 * it mints for the active board (never for an agent), relays only MC's read
 * tools to `jarvis/tool`, never runs an agent tool, turns a refusal into an
 * honest "NOT read", and books its usage without an agent.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useVoiceLive, type VoiceLiveEnv } from "./useVoiceLive";

vi.mock("@/lib/api", () => ({ api: { voiceLive: {} } }));

type Handler = ((e: unknown) => void) | null;

class FakeDC {
  readyState = "connecting";
  onopen: Handler = null;
  onmessage: Handler = null;
  sent: string[] = [];
  send = (s: string) => this.sent.push(s);
  close = () => undefined;
  open() {
    this.readyState = "open";
    this.onopen?.({});
  }
  emit(event: object) {
    this.onmessage?.({ data: JSON.stringify(event) });
  }
}

class FakePC {
  dc = new FakeDC();
  connectionState = "new";
  ontrack: Handler = null;
  onconnectionstatechange: Handler = null;
  remote: unknown = null;
  close = () => undefined;
  createDataChannel = () => this.dc as unknown as RTCDataChannel;
  addTrack = () => undefined;
  createOffer = async () => ({ type: "offer", sdp: "v=0 offer" });
  setLocalDescription = async () => undefined;
  setRemoteDescription = async (d: unknown) => {
    this.remote = d;
  };
}

function setup(runJarvisTool?: VoiceLiveEnv["runJarvisTool"]) {
  const pcs: FakePC[] = [];
  const minted = {
    client_secret: "ek_test",
    expires_at: 1,
    model: "gpt-realtime-2.1",
    voice: "marin",
    calls_url: "https://api.openai.com/v1/realtime/calls",
    agent_name: "Helper",
    call_ref: "ref-j",
  };
  const env = {
    isSecureContext: () => true,
    getUserMedia: async () => ({ getTracks: () => [{ stop: () => undefined }] }) as unknown as MediaStream,
    createPeerConnection: () => {
      const pc = new FakePC();
      pcs.push(pc);
      return pc as unknown as RTCPeerConnection;
    },
    createAudioElement: () => ({ srcObject: null, play: async () => undefined }) as unknown as HTMLAudioElement,
    mintSession: vi.fn(async () => minted),
    mintJarvisSession: vi.fn(async () => minted),
    postOffer: async () => new Response("v=0 answer", { status: 201 }),
    runTool: vi.fn(async () => ({ output: {}, sent_text: null, mid_turn: false })),
    runJarvisTool: vi.fn(runJarvisTool ?? (async () => ({ output: { source: "tasks", text: "a · b", shown: 1, total: 1 } }))),
    progress: vi.fn(async () => ({ text: "", agent_final: false })),
    reportUsage: vi.fn(async () => ({ call_cost_usd: 0, today_usd: 0, budget_usd: 5, hang_up: null })),
    now: () => 1_000,
    setTimeout: () => 0 as unknown as ReturnType<typeof setTimeout>,
    clearTimeout: () => undefined,
  };
  return { env, pcs };
}

async function startJarvis(env: VoiceLiveEnv, pcs: FakePC[]) {
  const hook = renderHook(() => useVoiceLive("", "en", env));
  await act(async () => {
    await hook.result.current.start(undefined, undefined, "board-1");
  });
  await waitFor(() => expect(pcs[0]?.remote).not.toBeNull());
  act(() => pcs[0].dc.open());
  return { hook, pc: pcs[0] };
}

function call(pc: FakePC, name: string, args: object, callId: string) {
  act(() =>
    pc.dc.emit({
      type: "response.output_item.done",
      item: { type: "function_call", call_id: callId, name, arguments: JSON.stringify(args) },
    }),
  );
}

function outputs(pc: FakePC) {
  return pc.dc.sent.map((s) => JSON.parse(s)).filter((e) => e.type === "conversation.item.create");
}

describe("a Jarvis call", () => {
  it("mints for the board, never for an agent", async () => {
    const { env, pcs } = setup();
    await startJarvis(env, pcs);
    expect(env.mintJarvisSession).toHaveBeenCalledWith("board-1", "en");
    expect(env.mintSession).not.toHaveBeenCalled();
  });

  it("relays a read to MC and hands the framed result back", async () => {
    const { env, pcs } = setup();
    const { pc } = await startJarvis(env, pcs);
    call(pc, "find_tasks", { status: "inbox" }, "c1");
    await waitFor(() => expect(env.runJarvisTool).toHaveBeenCalledTimes(1));
    expect(env.runJarvisTool).toHaveBeenCalledWith({ call_ref: "ref-j", name: "find_tasks", arguments: { status: "inbox" } });
    await waitFor(() => expect(outputs(pc)).toHaveLength(1));
    expect(JSON.parse(outputs(pc)[0].item.output)).toEqual({ source: "tasks", text: "a · b", shown: 1, total: 1 });
  });

  it("never runs an agent tool, not even when the model names one", async () => {
    const { env, pcs } = setup();
    const { pc } = await startJarvis(env, pcs);
    call(pc, "send_to_agent", { text: "do it" }, "c2");
    call(pc, "stop_agent", {}, "c3");
    await act(async () => undefined);
    expect(env.runTool).not.toHaveBeenCalled();
    expect(env.runJarvisTool).not.toHaveBeenCalled();
    expect(env.progress).not.toHaveBeenCalled();
  });

  it("an area switched off is said honestly, never guessed", async () => {
    const { env, pcs } = setup(async () => {
      throw new Error('API 403: {"detail":{"reason":"area_off"}}');
    });
    const { pc } = await startJarvis(env, pcs);
    call(pc, "list_agents", {}, "c4");
    await waitFor(() => expect(outputs(pc)).toHaveLength(1));
    const out = JSON.parse(outputs(pc)[0].item.output);
    expect(out.error).toBe("area_off");
    expect(out.say).toMatch(/^NOT read: .*switched this area off/);
  });

  it("books its usage without an agent", async () => {
    const { env, pcs } = setup();
    const { hook } = await startJarvis(env, pcs);
    act(() => hook.result.current.hangUp());
    await waitFor(() => expect(env.reportUsage).toHaveBeenCalled());
    const body = env.reportUsage.mock.calls.at(-1)![0 as never] as Record<string, unknown>;
    expect(body.call_ref).toBe("ref-j");
    expect("agent_id" in body).toBe(false);
  });
});
