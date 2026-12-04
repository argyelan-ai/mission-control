/**
 * Crash isolation for registry content (ADR-107 §2.7): a throwing entry
 * shows one quiet card with a retry, its neighbours stay; retry mounts the
 * entry again. Sabotage probe: return `this.props.children` unconditionally
 * in `render()` → the error escapes and the test goes red.
 */
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { BuildingBlockBoundary } from "./BuildingBlockBoundary";

describe("BuildingBlockBoundary", () => {
  it("renders its children while they work", () => {
    render(
      <BuildingBlockBoundary message="broken" retryLabel="Reload">
        <p>fine</p>
      </BuildingBlockBoundary>,
    );
    expect(screen.getByText("fine")).toBeInTheDocument();
    expect(screen.queryByTestId("building-block-error")).not.toBeInTheDocument();
  });

  it("a throwing entry shows the card, the rest of the page stays, retry mounts it again", async () => {
    const err = vi.spyOn(console, "error").mockImplementation(() => {});
    let fail = true;
    const Flaky = () => {
      if (fail) throw new Error("boom");
      return <p>recovered</p>;
    };
    render(
      <div>
        <p>chat stays</p>
        <BuildingBlockBoundary message="This panel hit an error" retryLabel="Reload" entryId="flaky">
          <Flaky />
        </BuildingBlockBoundary>
      </div>,
    );
    expect(screen.getByTestId("building-block-error")).toHaveTextContent("This panel hit an error");
    expect(screen.getByText("chat stays")).toBeInTheDocument();
    fail = false;
    await userEvent.setup().click(screen.getByRole("button", { name: "Reload" }));
    expect(screen.getByText("recovered")).toBeInTheDocument();
    err.mockRestore();
  });
});
