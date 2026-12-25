/** The phone chat list stands on the template's near-black (Style A background), head included. */
import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";

const page = readFileSync(join(__dirname, "../page.tsx"), "utf8");

describe("/chats on the phone", () => {
  it("paints the Style A background under head, list and jobs, and marks itself for the status strip", () => {
    const root = /<div([^>]*)data-testid="chats-page"/.exec(page)?.[1] ?? "";
    expect(root).toMatch(/bg-ui-background/);
    expect(root).toMatch(/data-chats-page/);
  });
});
