import { useState } from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Button } from "../Button";
import { ChoiceGroup, Switch } from "../Choice";
import { EffortSlider } from "../EffortSlider";
import { Meter } from "../Indicators";
import { Input } from "../Input";
import { Dialog, Popover } from "../Overlay";
import { Tabs } from "../Tabs";

const ITEMS = [{ value: "a", title: "First" }, { value: "b", title: "Second" }, { value: "c", title: "Third" }];

function setPhone(phone: boolean) {
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: phone && query.includes("767"), media: query, addEventListener() {}, removeEventListener() {} }));
}
afterEach(() => vi.unstubAllGlobals());

describe("Button, Input", () => {
  it("a disabled button does nothing; a caller's class cannot shrink the finger target", async () => {
    const onClick = vi.fn();
    render(<Button disabled className="h-6" onClick={onClick}>Send</Button>);
    const button = screen.getByRole("button", { name: "Send" });
    await userEvent.click(button, { pointerEventsCheck: 0 });
    expect(onClick).not.toHaveBeenCalled();
    expect(button.className).toContain("touch:min-h-11");
  });

  it("the field keeps its frame next to its colour, and its own class", () => {
    render(<Input aria-label="Search" className="mt-2" />);
    const frame = screen.getByRole("textbox", { name: "Search" }).parentElement!;
    for (const c of ["hairline", "border-ui-input", "mt-2", "touch:h-11"]) expect(frame.className.split(/\s+/)).toContain(c);
  });
});

describe("keyboard", () => {
  it("arrows move through a choice group", async () => {
    function Host() {
      const [value, setValue] = useState("a");
      return <ChoiceGroup label="Reach" items={ITEMS} value={value} onValueChange={setValue} />;
    }
    render(<Host />);
    await userEvent.tab();
    expect(screen.getByRole("radio", { name: "First" })).toHaveFocus();
    await userEvent.keyboard("{ArrowDown}");
    expect(screen.getByRole("radio", { name: "Second" })).toBeChecked();
  });

  it("arrows move through tabs and skip nothing", async () => {
    function Host() {
      const [value, setValue] = useState("a");
      return <Tabs label="Program" items={ITEMS.map((i) => ({ value: i.value, label: i.title }))} value={value} onValueChange={setValue} />;
    }
    render(<Host />);
    await userEvent.tab();
    await userEvent.keyboard("{ArrowRight}");
    await waitFor(() => expect(screen.getByRole("tab", { name: "Second" })).toHaveAttribute("aria-selected", "true"));
  });

  it("Space toggles a switch", async () => {
    const onChange = vi.fn();
    render(<Switch label="Show thinking" checked={false} onCheckedChange={onChange} />);
    await userEvent.tab();
    await userEvent.keyboard(" ");
    expect(onChange).toHaveBeenCalledWith(true);
  });
});

describe.each([["desktop", false], ["phone", true]] as const)("overlays, %s", (_name, phone) => {
  it.each([["Dialog", Dialog], ["Popover", Popover]] as const)("%s: outside the caller, in the scope, named; Esc closes and gives the focus back", async (_n, Overlay) => {
    setPhone(phone);
    const { container } = render(<Overlay title="Model" hideTitle trigger={<Button>Open</Button>}><Button>Inside</Button></Overlay>);
    const trigger = screen.getByRole("button", { name: "Open" });
    await userEvent.click(trigger);
    const panel = await screen.findByRole("dialog", { name: "Model" });
    expect(container).not.toContainElement(panel);
    expect(panel).toHaveClass("ui-scope");
    await waitFor(() => expect(panel.contains(document.activeElement)).toBe(true));
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(trigger).toHaveFocus());
  });
});

describe("a small popover on the phone", () => {
  it.each([[true, false], [false, true]])("small=%s: a sheet over a scrim? %s", async (small, sheet) => {
    setPhone(true);
    render(<Popover small={small} title="Menu" trigger={<Button>Open</Button>}>x</Popover>);
    await userEvent.click(screen.getByRole("button", { name: "Open" }));
    await screen.findByRole("dialog", { name: "Menu" });
    expect(!!screen.queryByTestId("overlay-backdrop")).toBe(sheet);
  });
});

describe("EffortSlider", () => {
  it("offers exactly the reported levels, in words", () => {
    render(<EffortSlider levels={["low", "high", "max"]} value="high" onValueChange={() => {}} />);
    const slider = screen.getByRole("slider");
    expect(slider).toHaveAttribute("max", "2");
    expect(slider).toHaveAttribute("aria-valuetext", "High");
    expect(screen.queryByText("Medium")).toBeNull();
  });

  it("shows the confirmed level, not the wished one", async () => {
    const onChange = vi.fn();
    render(<EffortSlider levels={["low", "high", "max"]} value="high" onValueChange={onChange} />);
    const slider = screen.getByRole("slider") as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(slider, "2");
      slider.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(onChange).toHaveBeenCalledWith("max");
    expect(slider).toHaveAttribute("aria-valuetext", "High");
  });

  // Unknown is not a level: nothing may look chosen (ADR-117 §4.3).
  it.each([["not reported", undefined], ["a level the model does not list", "xhigh"]])("%s: stops, but no bar, no thumb, no chosen word", (_name, value) => {
    const { container } = render(<EffortSlider levels={["low", "high", "max"]} value={value} onValueChange={() => {}} />);
    expect(screen.getByRole("slider")).toHaveAttribute("aria-valuetext", "Not reported");
    for (const word of ["Low", "High", "Max"]) expect(screen.getByText(word)).toBeInTheDocument();
    expect(container.querySelector(".ui-effort-fill, .ui-effort-thumb, .ui-effort-word")).toBeNull();
    expect(container.querySelector("[data-level]")).toBeNull();
  });

  it.each([["the lowest", 0, "low"], ["the highest", 2, "max"]])("not reported: %s level can be chosen", async (_name, index, level) => {
    const onChange = vi.fn();
    render(<EffortSlider levels={["low", "high", "max"]} onValueChange={onChange} />);
    const slider = screen.getByRole("slider") as HTMLInputElement;
    // Like a browser: no event when the field already holds the picked value.
    const before = slider.value;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(slider, String(index));
      if (slider.value !== before) slider.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(onChange.mock.calls).toEqual([[level]]);
  });

  it("is not there when the model has no levels", () => {
    const { container } = render(<EffortSlider levels={[]} value="" onValueChange={() => {}} />);
    expect(container).toBeEmptyDOMElement();
  });
});

it("Meter stays within 0–100", () => {
  render(<Meter pct={140} label="Used" />);
  expect(screen.getByRole("meter", { name: "Used" })).toHaveAttribute("aria-valuenow", "100");
});
