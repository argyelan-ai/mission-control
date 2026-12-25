import { describe, expect, it } from "vitest";
import { chatRowTime, liftWaiting, rowMeta, splitYesterday, waitedMinutes, type ChatListEntry } from "@/lib/chatList";
import { waitingOf } from "@/lib/liveStep";
import { modelMaker } from "@/lib/modelMakers";

const row = (over: Partial<ChatListEntry> = {}): ChatListEntry => ({
  key: "chat:c1", kind: "agent", id: "a1", title: "T", at: null, state: "idle", href: "/chat?id=c1", chatId: "c1", ...over,
});

describe("chat row meta line", () => {
  it("names the program, the short model and the box", () => {
    expect(rowMeta(row({ harnessLabel: "omp", model: "org/DeepSeek-V4.1-Flash", boxName: "Box A" }))).toBe(
      "omp · DeepSeek V4.1 Flash · Box A",
    );
  });
  it("uses the catalogue's display name when it has one, else the id", () => {
    expect(rowMeta(row({ harnessLabel: "Claude Code", model: "claude-opus-5", modelLabel: "Claude Opus 5" }))).toBe("Claude Code · Claude Opus 5");
    expect(rowMeta(row({ harnessLabel: "omp", model: "org/Own", modelLabel: null }))).toBe("omp · Own");
  });
  it("leaves out what is not known, and is empty with nothing", () => {
    expect(rowMeta(row({ harnessLabel: "Claude Code", model: "claude-sonnet-5-5" }))).toBe("Claude Code · Sonnet 5.5");
    expect(rowMeta(row())).toBe("");
  });
});

describe("model makers", () => {
  it.each([
    ["org/DeepSeek-V4.1-Flash-1214", "deepseek"],
    ["Qwen3.8-27B-NVFP4", "qwen"],
    ["GLM-5.3-Flash-EXL3", "zai"],
    ["gpt-5.5", "openai"],
    ["claude-sonnet-5-5", "claude"],
    ["nvidia/Nemotron-Ultra", "nvidia"],
  ])("%s is made by %s", (model, key) => expect(modelMaker(model)?.key).toBe(key));
  it("an unknown or missing model has no maker", () => {
    expect(modelMaker("my-own-finetune")).toBeNull();
    expect(modelMaker(null)).toBeNull();
  });
});

describe("waiting from the live look", () => {
  const live = [
    { chatId: "c1", agentId: "a1", main: false, working: false, waiting: true, step: null, waitingSince: "2026-12-24T10:00:00Z" },
    { chatId: "c2", agentId: "a1", main: false, working: true, waiting: false, step: null },
  ];
  it("finds the rows whose chat waits, with since when", () => {
    const got = waitingOf([row(), row({ key: "chat:c2", chatId: "c2" })], live);
    expect([...got]).toEqual([["chat:c1", "2026-12-24T10:00:00Z"]]);
  });
  it("moves a waiting row into Needs you, out of its day", () => {
    const view = { waiting: [] as ChatListEntry[], pinned: [] as ChatListEntry[], today: [row(), row({ key: "chat:c2", chatId: "c2" })], earlier: [] as ChatListEntry[], menus: new Map() };
    const out = liftWaiting(view, new Map([["chat:c1", "2026-12-24T10:00:00Z"]]));
    expect(out.waiting.map((e) => [e.key, e.state, e.waitingSince])).toEqual([["chat:c1", "waiting", "2026-12-24T10:00:00Z"]]);
    expect(out.today.map((e) => e.key)).toEqual(["chat:c2"]);
  });
  it("counts whole minutes, never below one", () => {
    const now = new Date("2026-12-24T10:03:40Z");
    expect(waitedMinutes("2026-12-24T10:00:00Z", now)).toBe(3);
    expect(waitedMinutes("2026-12-24T10:03:30Z", now)).toBe(1);
    expect(waitedMinutes(null, now)).toBeNull();
  });
});

describe("splitYesterday — the template's Gestern group", () => {
  const now = new Date(2026, 11, 24, 18, 0);
  const at = (d: number, h: number) => new Date(2026, 11, d, h, 0).toISOString();
  it("puts the chats of the day before in Yesterday and keeps the rest Earlier, in order", () => {
    const rows = [row({ key: "a", at: at(23, 22) }), row({ key: "b", at: at(23, 1) }), row({ key: "c", at: at(22, 23) }), row({ key: "d", at: null })];
    const { yesterday, older } = splitYesterday(rows, now);
    expect(yesterday.map((r) => r.key)).toEqual(["a", "b"]);
    expect(older.map((r) => r.key)).toEqual(["c", "d"]);
  });
  it("counts a calendar day across a month's end", () => {
    const first = new Date(2027, 0, 1, 9, 0);
    expect(splitYesterday([row({ key: "x", at: new Date(2026, 11, 31, 23, 0).toISOString() })], first).yesterday).toHaveLength(1);
  });
});

describe("chatRowTime — yesterday", () => {
  it("says Yesterday / Gestern for the day before, as the template does", () => {
    const now = new Date(2026, 11, 24, 18, 0);
    const y = new Date(2026, 11, 23, 9, 30).toISOString();
    expect(chatRowTime(y, "de", now)).toBe("Gestern");
    expect(chatRowTime(y, "en", now)).toBe("Yesterday");
    expect(chatRowTime(new Date(2026, 11, 22, 9, 30).toISOString(), "de", now)).toBe("22.12.");
  });
});
