/** A job that starts after the block was empty still appears (the block keeps asking). */
import { describe, expect, it, vi } from "vitest";
import { act, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { NextIntlClientProvider } from "next-intl";
import en from "../../../../messages/en.json";

const listJobs = vi.fn(async (): Promise<unknown[]> => []);
vi.mock("@/lib/api", () => ({
  api: {
    schedule: { listJobs: () => listJobs() },
    heads: { list: vi.fn(async () => ({ runs: [] })) },
  },
}));

import { JobsBlock } from "../JobsBlock";

describe("JobsBlock keeps looking while it is empty", () => {
  it("draws a job that appears after the first empty answer", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <NextIntlClientProvider locale="en" messages={en}>
            <JobsBlock />
          </NextIntlClientProvider>
        </QueryClientProvider>,
      );
      await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      expect(screen.queryByTestId("jobs-block")).toBeNull();
      listJobs.mockResolvedValue([{ id: "j1", name: "Nightly", enabled: true, last_run_at: new Date().toISOString(), last_run_status: "success" }]);
      await act(async () => { await vi.advanceTimersByTimeAsync(61_000); });
      expect(await screen.findByTestId("job-row")).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });
});
