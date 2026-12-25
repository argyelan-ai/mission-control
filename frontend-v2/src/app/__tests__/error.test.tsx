import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

vi.mock("@/components/layout/AppShell", () => ({ default: ({ children }: { children: React.ReactNode }) => <div data-testid="app-shell">{children}</div> }));
import PageError from "../error";

it("a page that broke keeps the menu, says so in the UI's words and offers two ways on", () => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  const reset = vi.fn();
  render(<PageError error={new Error("secret detail")} reset={reset} />);
  expect(screen.getByTestId("app-shell")).toContainElement(screen.getByRole("heading", { level: 1 }));
  const home = screen.getByRole("link", { name: /Go to home/ });
  expect(home).toHaveAttribute("href", "/chats");
  // Loading it again keeps the place: that comes first.
  expect(screen.getByRole("button", { name: "Load again" }).compareDocumentPosition(home) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Load again" }));
  expect(reset).toHaveBeenCalled();
  expect(document.body).not.toHaveTextContent("secret detail");
});
