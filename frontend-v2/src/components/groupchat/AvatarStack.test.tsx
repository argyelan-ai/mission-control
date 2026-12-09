/**
 * AvatarStack — vitest.
 *
 * Covered: how many circles are really rendered, the "+N" overflow from
 * `max`, the screen-reader label (the icons themselves are aria-hidden) and the
 * empty list, which must render nothing at all.
 */
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { AvatarStack } from "./AvatarStack";

type Member = { id: string; emoji: string | null; name: string };

function mkMembers(names: string[]): Member[] {
  return names.map((name, i) => ({ id: `m-${i}`, emoji: null, name }));
}

describe("AvatarStack", () => {
  it("renders one circle per member when the list fits within max", () => {
    render(<AvatarStack members={mkMembers(["Rex", "Cody", "Alpha"])} />);
    expect(screen.getAllByTestId("avatar-stack-item")).toHaveLength(3);
    expect(screen.queryByTestId("avatar-stack-more")).not.toBeInTheDocument();
  });

  it('shows "+2" as a trailing circle when 5 members exceed the default max of 3', () => {
    render(<AvatarStack members={mkMembers(["Rex", "Cody", "Alpha", "Hermes", "Mia"])} />);
    expect(screen.getAllByTestId("avatar-stack-item")).toHaveLength(3);
    expect(screen.getByText("+2")).toBeInTheDocument();
  });

  it("honours a custom max instead of the default", () => {
    render(<AvatarStack members={mkMembers(["Rex", "Cody", "Alpha", "Hermes", "Mia"])} max={4} />);
    expect(screen.getAllByTestId("avatar-stack-item")).toHaveLength(4);
    expect(screen.getByText("+1")).toBeInTheDocument();
  });

  it("names every member — including the hidden ones — for screen readers", () => {
    render(<AvatarStack members={mkMembers(["Rex", "Cody", "Alpha", "Hermes"])} />);
    expect(screen.getByRole("img", { name: "Rex, Cody, Alpha, Hermes" })).toBeInTheDocument();
  });

  it("renders nothing at all for an empty member list", () => {
    const { container } = render(<AvatarStack members={[]} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("sizes the circles from the size prop", () => {
    render(<AvatarStack members={mkMembers(["Rex"])} size={28} />);
    const circle = screen.getByTestId("avatar-stack-item");
    expect(circle).toHaveStyle({ width: "28px", height: "28px" });
  });
});
