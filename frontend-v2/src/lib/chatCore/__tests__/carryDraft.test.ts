import { beforeEach, expect, it } from "vitest";
import { createOutbox } from "../outbox";
import { currentTab } from "../tab";
import { carryDraftText } from "../useChat";

const box = (id: string) => createOutbox(id, window.localStorage, "", currentTab().name);
const FILE = { id: "f1", name: "a.png", size: 3, mime: "image/png" };

beforeEach(() => window.localStorage.clear());

it("the text goes along to the other agent's new chat; files stay with the agent that has them", () => {
  box("new-a").saveDraft({ text: "typed", files: [FILE] });
  carryDraftText("new-a", "new-b");
  expect(box("new-b").draft()).toMatchObject({ text: "typed", files: [] });
  expect(box("new-a").draft()).toMatchObject({ text: "", files: [FILE] });
});

it("what already stood there is kept, and nothing typed changes nothing", () => {
  box("new-b").saveDraft({ text: "older", files: [FILE] });
  carryDraftText("new-a", "new-b");
  expect(box("new-b").draft().text).toBe("older");
  box("new-a").saveDraft({ text: "typed", files: [] });
  carryDraftText("new-a", "new-b");
  expect(box("new-b").draft()).toMatchObject({ text: "older\n\ntyped", files: [FILE] });
  carryDraftText("new-b", "new-b");
  expect(box("new-b").draft().text).toBe("older\n\ntyped");
});

it("a quote goes along with the text, after what already stood there", () => {
  box("new-b").saveDraft({ text: "", files: [], quotes: ["older quote"] });
  box("new-a").saveDraft({ text: "", files: [], quotes: ["older quote", "new quote"] });
  carryDraftText("new-a", "new-b");
  expect(box("new-b").draft()).toMatchObject({ text: "", quotes: ["older quote", "new quote"] });
  expect(box("new-a").draft().quotes ?? []).toEqual([]);
});
