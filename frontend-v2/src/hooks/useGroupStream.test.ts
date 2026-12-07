import { describe, it, expect } from "vitest";
import { applyGroupPreviewEvent, type GroupPreviews } from "./useGroupStream";

// Pure preview slot of the group room (live layer A in the group chat):
// `group.preview {agent_id, text, ts}` per member; empty text clears.
// What is tested is the pure function — the hook itself hangs on useSSE.

const A = "agent-a";
const B = "agent-b";

describe("applyGroupPreviewEvent", () => {
  it("creates a preview per speaker and replaces it on the next frame", () => {
    let p: GroupPreviews = {};
    p = applyGroupPreviewEvent(p, "group.preview", { agent_id: A, text: "Ich", ts: "1" });
    p = applyGroupPreviewEvent(p, "group.preview", { agent_id: B, text: "We", ts: "2" });
    p = applyGroupPreviewEvent(p, "group.preview", { agent_id: A, text: "I am thinking", ts: "3" });
    expect(p).toEqual({ [A]: { text: "I am thinking", ts: "3" }, [B]: { text: "We", ts: "2" } });
  });

  it("clears the preview on empty text (finished answer / idle / new session)", () => {
    let p: GroupPreviews = { [A]: { text: "x", ts: "1" }, [B]: { text: "y", ts: "1" } };
    p = applyGroupPreviewEvent(p, "group.preview", { agent_id: A, text: "", ts: null });
    expect(p).toEqual({ [B]: { text: "y", ts: "1" } });
  });

  it("clears the speaker's preview as soon as their message is in the room", () => {
    let p: GroupPreviews = { [A]: { text: "x", ts: "1" }, [B]: { text: "y", ts: "1" } };
    p = applyGroupPreviewEvent(p, "group.message_posted", {
      message: { sender_type: "agent", sender_id: A, body: "fertig" },
    });
    expect(p).toEqual({ [B]: { text: "y", ts: "1" } });
  });

  it("leaves foreign events unchanged (same reference — no re-render)", () => {
    const p: GroupPreviews = { [A]: { text: "x", ts: "1" } };
    expect(applyGroupPreviewEvent(p, "group.turn_started", { speaker: A })).toBe(p);
    expect(applyGroupPreviewEvent(p, "group.message_posted", { message: { sender_type: "user", sender_id: null } })).toBe(p);
  });
});
