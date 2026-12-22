/** The closed lists of `docs/specs/chat-journal.md`, `chat-entries.md` and
 *  `chat-commands.md`: every
 *  code and reason has its words in both languages. */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";

const spec = (name: string) => readFileSync(join(__dirname, "../../../../../docs/specs", name), "utf8");
/** The words in backticks of one table row; what stands in brackets explains. */
const listed = (where: string) => {
  const row = spec("chat-journal.md").split("\n").find((l) => l.startsWith(`| \`${where}\` |`))!;
  return [...row.split("|")[2].replace(/\([^)]*\)/g, "").matchAll(/`([a-z_]+)`/g)].map((m) => m[1]);
};
const found = [...spec("chat-entries.md").split("## `gap.reason`")[1].split("## The state of the chat")[0].matchAll(/^\| `([a-z_]+)`(?: · `([a-z_]+)`)? \|/gm)].flatMap((m) => [m[1], m[2]].filter(Boolean));

const refusals = [...spec("chat-commands.md").split("## Every refusal")[1].matchAll(/^\| \d{3} \| `([a-z_]+)`(?: · `([a-z_]+)`)? \|/gm)].flatMap((m) => [m[1], m[2]].filter(Boolean));

describe.each([["en", en], ["de", de]])("%s", (_l, messages) => {
  const words = messages.conversation;
  it.each(["error.code", "notice.code", "turn_ended.code"])("%s", (where) => {
    expect(listed(where).length).toBeGreaterThan(5);
    expect(listed(where).filter((c) => !(c in words.code))).toEqual([]);
  });
  it("every refusal of a command", () => {
    expect(refusals.length).toBeGreaterThan(12);
    expect(refusals.filter((c) => !(c in words.reason))).toEqual([]);
  });
  it("gap.reason", () => {
    expect(found.length).toBeGreaterThan(4);
    expect([...listed("gap.reason"), ...found].filter((c) => !(c in words.gap))).toEqual([]);
  });
});
