/** The jobs rows carry the template's icon (tabler calendar-repeat, as in the accepted prototype). */
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { NextIntlClientProvider } from "next-intl";
import en from "../../../../messages/en.json";

vi.mock("@/lib/api", () => ({
  api: {
    schedule: { listJobs: vi.fn(async () => [{ id: "j1", name: "Tests on main", enabled: true, last_run_at: new Date().toISOString(), last_run_status: "success" }]) },
    heads: { list: vi.fn(async () => ({ runs: [] })) },
  },
}));

import { JobsBlock } from "../JobsBlock";

describe("JobsBlock", () => {
  it("draws the calendar-repeat icon of the template on each row", async () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <NextIntlClientProvider locale="en" messages={en}>
          <JobsBlock />
        </NextIntlClientProvider>
      </QueryClientProvider>,
    );
    const row = await screen.findByTestId("job-row");
    expect(row.querySelector("svg.tabler-icon-calendar-repeat")).not.toBeNull();
  });
});
