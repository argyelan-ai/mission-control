import type { ScheduledJob } from "@/lib/types";
import type { HeadRun } from "@/lib/heads";
import { chatEntryHref } from "@/lib/chatHistory";

export type JobRowState = "running" | "done" | "failed" | "planned";
export type JobRow = { key: string; title: string; href: string; state: JobRowState; at: string | null };

const RECENT_MS = 12 * 60 * 60 * 1000;
const MAX_ROWS = 3;

/**
 * The jobs block at the end of the chat list (template 24.12.2026): head
 * runs that run now or ended in the last hours, then the enabled scheduled
 * jobs with their last state (or when they run next). At most three rows;
 * none at all when there is nothing (K3). Read from the lists the app
 * already loads (`/heads`, `/schedule/jobs`).
 */
export function jobRows(
  jobs: readonly Pick<ScheduledJob, "id" | "name" | "enabled" | "last_run_at" | "last_run_status" | "next_run_at">[],
  runs: readonly Pick<HeadRun, "run_id" | "title" | "state" | "created_at" | "exited_at">[],
  now: Date = new Date(),
): JobRow[] {
  const heads: JobRow[] = [];
  for (const run of runs) {
    const live = run.state === "running" || run.state === "starting";
    const ended = run.exited_at ? Date.parse(run.exited_at) : NaN;
    const recent = !Number.isNaN(ended) && now.getTime() - ended < RECENT_MS;
    if (!live && !(recent && (run.state === "passed" || run.state === "failed"))) continue;
    heads.push({
      key: `head:${run.run_id}`,
      title: run.title ?? run.run_id,
      href: chatEntryHref("head", run.run_id),
      state: live ? "running" : run.state === "passed" ? "done" : "failed",
      at: live ? run.created_at : run.exited_at,
    });
  }
  heads.sort((a, b) => Number(b.state === "running") - Number(a.state === "running"));
  const scheduled: JobRow[] = jobs
    .filter((j) => j.enabled)
    .sort((a, b) => (b.last_run_at ?? "").localeCompare(a.last_run_at ?? ""))
    .map((j) => ({
      key: `job:${j.id}`,
      title: j.name,
      href: "/schedule",
      state: j.last_run_status === "success" ? "done" : j.last_run_status === "failed" ? "failed" : "planned",
      at: j.last_run_status ? j.last_run_at : j.next_run_at,
    }));
  return [...heads, ...scheduled].slice(0, MAX_ROWS);
}
