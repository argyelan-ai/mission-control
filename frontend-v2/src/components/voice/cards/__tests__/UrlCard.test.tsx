import { describe, expect, it } from "vitest";
import { render } from "@testing-library/react";
import { UrlCard } from "../UrlCard";

const noop = () => {};

describe("UrlCard", () => {
  it("never loads an external image (no third-party favicon)", () => {
    const { container } = render(
      <UrlCard data={{ url: "https://example.com/a", domain: "example.com" }} title="Docs" onClose={noop} />,
    );
    for (const img of Array.from(container.querySelectorAll("img"))) {
      const src = img.getAttribute("src") ?? "";
      expect(src.startsWith("/") || src.startsWith("data:") || src.startsWith("blob:")).toBe(true);
    }
    expect(container.innerHTML).not.toMatch(/google\.com|favicon/i);
  });

  it("links an https URL in a new tab with noopener noreferrer and shows its host", () => {
    const { container, getByText } = render(
      <UrlCard data={{ url: "https://docs.example.com/page" }} title="Docs" onClose={noop} />,
    );
    const a = container.querySelector("a");
    expect(a).not.toBeNull();
    expect(a!.getAttribute("href")).toBe("https://docs.example.com/page");
    expect(a!.getAttribute("rel")).toBe("noopener noreferrer");
    expect(getByText("docs.example.com")).toBeTruthy();
  });

  it("shows the host of the URL, not a claimed domain that differs", () => {
    const { container, queryByText } = render(
      <UrlCard data={{ url: "https://evil.example.net/x", domain: "bank.example.com" }} onClose={noop} />,
    );
    expect(container.textContent).toContain("evil.example.net");
    expect(queryByText("bank.example.com")).toBeNull();
  });

  it.each([
    "http://example.com/a",
    "javascript:alert(1)",
    "data:text/html,<b>x</b>",
    "not a url",
  ])("renders %s as plain text without any link", (url) => {
    const { container } = render(<UrlCard data={{ url }} title="T" onClose={noop} />);
    expect(container.querySelector("a")).toBeNull();
    expect(container.querySelector("[href]")).toBeNull();
  });

  it("shows only the host as plain text for a non-https URL", () => {
    const { container } = render(<UrlCard data={{ url: "http://plain.example.org/path?q=1" }} onClose={noop} />);
    expect(container.textContent).toContain("plain.example.org");
    expect(container.textContent).not.toContain("/path?q=1");
  });
});
