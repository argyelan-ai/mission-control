import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { Prose } from "@/components/conversation/Prose";

const ABOUT = "You are at ~51 fps now, realistic is **+20 %**, another layer hardly helps (~+3–5 %).";

describe.each([
  ["Prose", (text: string) => <Prose text={text} />],
  ["MarkdownContent", (text: string) => <MarkdownContent content={text} />],
])("%s", (_, show) => {
  it("reads one tilde as about, not as a strike", () => {
    const { container } = render(show(ABOUT));
    expect(container.querySelector("del")).toBeNull();
    expect(container.textContent).toContain("~51 fps");
    expect(container.textContent).toContain("(~+3–5 %)");
  });

  it("still strikes what stands between two tildes", () => {
    const { container } = render(show("Take ~~this~~ that."));
    expect(container.querySelector("del")?.textContent).toBe("this");
  });
});
