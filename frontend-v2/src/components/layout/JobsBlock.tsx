"use client";

import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { useQuery } from "@tanstack/react-query";
import { IconCalendarRepeat } from "@tabler/icons-react";
import { api } from "@/lib/api";
import type { HeadRun } from "@/lib/heads";
import { chatRowTime } from "@/lib/chatList";
import { jobRows, type JobRow } from "@/lib/navJobs";
import { runningModels } from "@/lib/runningModels";

/**
 * "Jobs" at the end of the chat list (template 24.12.2026): head runs and
 * scheduled jobs with their last state, from the lists the app already loads
 * (the same queries and caches as the inbox and the schedule page). Nothing
 * is drawn while there are none (K3).
 */
export function JobsBlock({ onNavigate }: { onNavigate?: () => void }) {
  const t = useTranslations("cockpit");
  const locale = useLocale();
  const { data: jobs } = useQuery({
    queryKey: ["schedule-jobs"],
    queryFn: () => api.schedule.listJobs(),
    refetchInterval: 60_000,
    retry: false,
  });
  // Heads answer 404 while the feature is off: then there are no head rows.
  const { data: heads } = useQuery<{ runs: HeadRun[] }>({
    queryKey: ["heads", "runs", "all"],
    queryFn: () => api.heads.list(),
    refetchInterval: 30_000,
    retry: false,
  });
  const rows = jobRows(Array.isArray(jobs) ? jobs : [], Array.isArray(heads?.runs) ? heads.runs : []);
  if (rows.length === 0) return null;
  const words = (r: JobRow) => {
    const time = r.at ? chatRowTime(r.at, locale) : null;
    if (r.state === "running") return t("jobRunning");
    const key = r.state === "done" ? "jobDone" : r.state === "failed" ? "jobFailed" : "jobPlanned";
    return time ? t(`${key}At`, { time }) : t(key);
  };
  return (
    <section data-testid="jobs-block" aria-label={t("jobs")} className="ui-scope font-sans shrink-0 border-t border-ui-border px-2 pb-2">
      <h3 className="px-2 pt-4 touch:pt-5 pb-1 text-xs font-medium text-ui-muted-foreground">{t("jobs")}</h3>
      <ul>
        {rows.map((r) => (
          <li key={r.key}>
            <Link
              href={r.href}
              onClick={onNavigate}
              data-testid="job-row"
              data-state={r.state}
              className="flex items-center gap-3 h-9 touch:h-12 rounded-lg px-2 transition-colors hover:bg-ui-muted/70"
            >
              <span aria-hidden className="flex w-7 touch:w-8 shrink-0 items-center justify-center">
                <IconCalendarRepeat size={16} stroke={1.75} className="text-ui-muted-foreground" />
              </span>
              <span className="min-w-0 flex-1 truncate text-sm text-ui-foreground/85">{r.title}</span>
              <span className={`flex items-center gap-1.5 text-xs ${r.state === "failed" ? "text-ui-destructive" : "text-ui-muted-foreground"}`}>
                {r.state === "running" && <span aria-hidden className="size-1.5 rounded-full bg-ui-primary" />}
                {words(r)}
              </span>
            </Link>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** "2 running" at Models: the watcher's stored view (no probe); null = unknown. */
export function useRunningModels(): number | null {
  const { data, isError } = useQuery({
    queryKey: ["runtimes", "live-status"],
    queryFn: () => api.runtimes.liveStatus(),
    refetchInterval: 30_000,
    retry: false,
  });
  return isError ? null : runningModels(data);
}
