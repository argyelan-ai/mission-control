"use client";

/**
 * The fixed line above a working stretch's rows: "1 failed · 8 tools ·
 * 9× thought · 9 min" (operator decision 17.12.2026). Not a button and never
 * collapses anything — every row below stays visible (PR #1175); the line only
 * says, at a glance, how much work it was and whether something failed.
 *
 * The failure stands first and in words (user test 21.11.2026: it was cut off
 * at the end of a long line), in the step-failed tone (K20, `STEP_FAILED_TONE`)
 * — the same tone as the failed row's dot below it.
 */
import { useLocale, useTranslations } from "next-intl";
import { C, STATUS_TEXT, STEP_FAILED_TONE } from "@/lib/colors";
import { formatDuration, secondsBetween } from "@/lib/taskDetail/format";
import type { ActivityEvent } from "./buildTimelineItems";

export interface RunSummary {
  tools: number;
  thoughts: number;
  failed: number;
}

export function summarizeRun(events: ActivityEvent[]): RunSummary {
  let tools = 0;
  let thoughts = 0;
  let failed = 0;
  for (const ev of events) {
    if (ev.kind === "thinking") {
      thoughts += 1;
    } else {
      tools += 1;
      if (ev.status === "error") failed += 1;
    }
  }
  return { tools, thoughts, failed };
}

/** From the run's first step to the agent's next step (`endTs`). A finished
 *  duration starts at 1 min (K17); an open or unknown span says nothing. */
export function runDuration(
  events: ActivityEvent[],
  endTs: string | null | undefined,
  locale: string,
): string | null {
  if (!endTs || events.length === 0) return null;
  const seconds = secondsBetween(events[0].ts, endTs);
  if (seconds == null || seconds < 60) return null;
  return formatDuration(seconds, locale);
}

export function ToolListSummary({
  events,
  endTs,
}: {
  events: ActivityEvent[];
  endTs: string | null;
}) {
  const t = useTranslations("sessions.toolList");
  const locale = useLocale();
  const { tools, thoughts, failed } = summarizeRun(events);
  const parts: string[] = [];
  if (tools > 0) parts.push(t("tools", { count: tools }));
  if (thoughts > 0) parts.push(t("thoughts", { count: thoughts }));
  const duration = runDuration(events, endTs, locale);
  if (duration) parts.push(duration);
  if (parts.length === 0 && failed === 0) return null;
  return (
    // px-4 + md:px-1 = the rows' own edge (WORK_ROW_EDGE): the line starts
    // where the row icons start, on the phone and on desktop (K9).
    <div className="md:px-1">
      <p
        data-testid="tool-list-summary"
        className="m-0 px-4 pt-2 pb-1 text-xs tabular-nums"
        style={{ color: C.textMuted }}
      >
        {failed > 0 && (
          <>
            <span
              data-testid="tool-list-failed"
              className="font-medium"
              style={{ color: STATUS_TEXT[STEP_FAILED_TONE] }}
            >
              {t("failed", { count: failed })}
            </span>
            {parts.length > 0 && <span aria-hidden="true"> · </span>}
          </>
        )}
        {parts.join(" · ")}
      </p>
    </div>
  );
}
