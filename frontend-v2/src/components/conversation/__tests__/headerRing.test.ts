/**
 * One ring, one menu (phone header). jsdom does no layout, so this reads the
 * sources: the context ring stands in the header pill on the phone and is
 * gone from the field row there; the "..." is the chat list's own row menu.
 */
import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const SRC = join(dirname(fileURLToPath(import.meta.url)), "../../..");
const read = (rel: string) => readFileSync(join(SRC, rel), "utf-8");

describe("header ring and menu", () => {
  it("puts the ring in the header pill on the phone, once", () => {
    const view = read("components/conversation/ConversationView.tsx");
    expect(view).toMatch(/<Context state=\{chat\.store\.state\} header \/>/);
    expect(view).toMatch(/typeof actions === "function" \? actions\(\{ place, turned \}\) : actions/);
    expect(view).toMatch(/\{ring\}\{shown\}/);
    const row = read("components/conversation/ModelRow.tsx");
    // The phone's branch ends before the row's own ring.
    expect(row).toMatch(/if \(phone\) return [^;]*<ModelButton [^;]*;[\s\S]*?<Context state=\{state\} \/>/);
    expect(row.match(/<Context /g)).toHaveLength(1);
  });

  it("reuses the chat list row menu for the header '...'", () => {
    const more = read("components/layout/ChatMoreMenu.tsx");
    expect(more).toContain("<ChatRowMenu");
    expect(more).toContain("useRowActions(");
    expect(more).toContain("applyRecordFacts(");
    expect(more).not.toMatch(/\["rename"|label: |RowAction\[\]/);
    const page = read("app/chat/page.tsx");
    expect(page).toContain("<ChatMoreMenu entry={entry}");
  });
});
