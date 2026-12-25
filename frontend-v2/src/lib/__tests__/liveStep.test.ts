import { describe, expect, it } from "vitest";
import { STEP_KIND } from "@/lib/chatCore/steps";
import { LIVE_BUSY_MS, LIVE_KINDS, LIVE_QUIET_MS, iconKindOf, joinLive, waitingOf, liveMs, sameLine, stabilise, targetText, type LiveChat } from "@/lib/liveStep";

const chat = (over: Partial<LiveChat> = {}): LiveChat => ({
  chatId: "c1", agentId: "a1", main: true, working: true, waiting: false, step: { kind: "read", target: "prices.csv" }, ...over,
});
const row = (over: Record<string, unknown> = {}) => ({ key: "agent:a1", kind: "agent" as const, id: "a1", chatId: undefined as string | undefined, state: "working" as const, ...over });

describe("joinLive", () => {
  it("joins the agent's own chat by its agent, with the step", () => {
    expect(joinLive([row()], [chat()]).get("agent:a1")).toEqual({ step: { kind: "read", target: "prices.csv" } });
  });

  it("joins a further chat by its chat id, never by the agent", () => {
    const further = row({ key: "chat:c2", chatId: "c2" });
    const live = joinLive([row({ state: "idle" }), further], [chat({ chatId: "c2", main: false, step: { kind: "execute", target: null } })]);
    expect([...live.keys()]).toEqual(["chat:c2"]);
    expect(live.get("chat:c2")).toEqual({ step: { kind: "execute", target: null } });
  });

  it("says Works (step null) when it works and no step is known", () => {
    expect(joinLive([row()], [chat({ step: null })]).get("agent:a1")).toEqual({ step: null });
  });

  it("treats a kind this app does not know as no step, never as an invented one", () => {
    expect(joinLive([row()], [chat({ step: { kind: "teleport", target: "x" } })]).get("agent:a1")).toEqual({ step: null });
  });

  it("keeps a file name only for steps on a file", () => {
    expect(joinLive([row()], [chat({ step: { kind: "execute", target: "rm -rf /" } })]).get("agent:a1")).toEqual({ step: { kind: "execute", target: null } });
  });

  it("gives no line to a row that waits for the operator, whatever the server says", () => {
    expect(joinLive([row({ state: "waiting" })], [chat()]).size).toBe(0);
    expect(joinLive([row()], [chat({ waiting: true })]).size).toBe(0);
  });

  it("gives no line to a chat that does not work, a row that is off, or what is not an agent chat", () => {
    expect(joinLive([row()], [chat({ working: false })]).size).toBe(0);
    expect(joinLive([row({ state: "off" })], [chat()]).size).toBe(0);
    expect(joinLive([row({ kind: "group", key: "group:a1" }), row({ kind: "head", key: "head:a1" })], [chat()]).size).toBe(0);
  });

  it("gives nothing for an empty or missing answer", () => {
    expect(joinLive([row()], []).size).toBe(0);
    expect(joinLive([row()], null).size).toBe(0);
    expect(joinLive([row()], undefined).size).toBe(0);
  });

  it("does not give a further chat's step to the agent's own row", () => {
    expect(joinLive([row()], [chat({ main: false, chatId: "c2" })]).size).toBe(0);
  });
});

describe("one list of kinds", () => {
  it("every tool kind of the chain maps to the chain's own sign", () => {
    for (const kind of LIVE_KINDS) {
      if (kind === "think" || kind === "say" || kind === "agent") expect(iconKindOf(kind)).toBe(kind);
      else if (kind === "compact") expect(iconKindOf(kind)).toBe("note");
      else expect(iconKindOf(kind)).toBe(STEP_KIND[kind]);
    }
  });
});

describe("targetText", () => {
  it("masks a secret the way the chat does and writes hidden signs out", () => {
    expect(targetText("ghp_" + "a".repeat(30) + ".txt")).not.toContain("ghp_a");
    expect(targetText("invoice‮fdp.sh")).toBe("invoice⟨U+202E⟩fdp.sh");
  });
});

describe("poll", () => {
  it("asks quickly only while a chat works", () => {
    expect(liveMs([chat()])).toBe(LIVE_BUSY_MS);
    expect(liveMs([chat({ working: false, waiting: true })])).toBe(LIVE_QUIET_MS);
    expect(liveMs([])).toBe(LIVE_QUIET_MS);
    expect(liveMs(undefined)).toBe(LIVE_QUIET_MS);
    expect(LIVE_BUSY_MS).toBe(2000);
  });
});

describe("stabilise", () => {
  it("is the same map while nothing changed, and keeps every unchanged line as it was", () => {
    const a = joinLive([row(), row({ key: "chat:c2", chatId: "c2" })], [chat(), chat({ chatId: "c2", main: false })]);
    expect(stabilise(a, joinLive([row(), row({ key: "chat:c2", chatId: "c2" })], [chat(), chat({ chatId: "c2", main: false })]))).toBe(a);
    const b = stabilise(a, joinLive([row(), row({ key: "chat:c2", chatId: "c2" })], [chat(), chat({ chatId: "c2", main: false, step: { kind: "think", target: null } })]));
    expect(b).not.toBe(a);
    expect(b.get("agent:a1")).toBe(a.get("agent:a1"));
    expect(b.get("chat:c2")).toEqual({ step: { kind: "think", target: null } });
  });

  it("tells lines apart", () => {
    expect(sameLine({ step: null }, { step: null })).toBe(true);
    expect(sameLine({ step: null }, { step: { kind: "read", target: null } })).toBe(false);
    expect(sameLine({ step: { kind: "read", target: "a" } }, { step: { kind: "read", target: "b" } })).toBe(false);
    expect(sameLine(undefined, { step: null })).toBe(false);
  });
});

describe("an agent's own chat that carries its chat id (chat core rows)", () => {
  const own = row({ key: "chat:c1", chatId: "c1" });
  it("is joined for its waiting state", () => {
    const w = waitingOf([own], [chat({ working: false, waiting: true, waitingSince: "2026-12-24T10:00:00Z" })]);
    expect(w.get("chat:c1")).toBe("2026-12-24T10:00:00Z");
  });
  it("is joined for its live line", () => {
    expect(joinLive([own], [chat()]).get("chat:c1")).toEqual({ step: { kind: "read", target: "prices.csv" } });
  });
  it("a further chat is not given the state of the agent's own chat", () => {
    const w = waitingOf([row({ key: "chat:c2", chatId: "c2" })], [chat({ waiting: true })]);
    expect(w.size).toBe(0);
  });
});
