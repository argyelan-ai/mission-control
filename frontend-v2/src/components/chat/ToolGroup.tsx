"use client";

/**
 * ToolGroup — one tappable summary row standing in for a run of consecutive
 * tool/thinking events, the way the Claude app collapses an agent's working
 * stretch into "3 commands executed, 2 tools used ›".
 *
 * Why: a transcript's tool rows outnumber its prose by an order of magnitude.
 * Rendering each one is truthful but unreadable — the reader loses the
 * conversation inside the machinery. The group keeps every row (tap to open,
 * "Verbose" opens them all) while making the DEFAULT reading experience the
 * conversation itself.
 *
 * Grouping/boundary logic lives in ChatView (`buildTimelineItems`) — this
 * component only renders a run it is handed. `summarizeActivity` is exported
 * because the counting is the part with the interesting edge cases (thinking
 * vs. tool runs, error aggregation) and deserves its own tests, independent
 * of the i18n wording `toolGroupLabel` builds on top of it (review finding on
 * PR #756 round 2: the label used to be hardcoded German text inside a
 * component the rest of the English UI never mixes languages in).
 */
import { useContext, useEffect, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { AlertTriangle, ChevronRight } from "lucide-react";
import { C, STATUS_TEXT } from "@/lib/colors";
import type { ThinkingEvent, ToolEvent } from "@/lib/chatTypes";
import { ToolRow } from "./ToolRow";
import { ThinkingRow } from "./ThinkingRow";
import { ToolImages } from "./ToolImages";
import { useStreamingToolIds } from "./toolOutputStore";
import { RunningToolContext, toolKey } from "./runningTool";
import { formatDuration, secondsBetween } from "@/lib/taskDetail/format";
import type { DetailLevel } from "./chatOptions";

export type ActivityEvent = ToolEvent | ThinkingEvent;

/** Tool names that read as "a command executed" rather than "a tool used" —
 *  the distinction the Claude app's summary line makes. */
function isCommandTool(ev: ToolEvent): boolean {
  return ev.name === "Bash" || ev.name === "BashOutput";
}

export interface ActivitySummary {
  /** True when any tool in the run failed — drives the warning icon. */
  hasError: boolean;
  /** How many tool calls (commands included) ended in an error. */
  failed: number;
  commands: number;
  tools: number;
  thoughts: number;
}

export function summarizeActivity(events: ActivityEvent[]): ActivitySummary {
  let commands = 0;
  let tools = 0;
  let thoughts = 0;
  let failed = 0;

  for (const ev of events) {
    if (ev.kind === "thinking") {
      thoughts += 1;
      continue;
    }
    if (ev.status === "error") failed += 1;
    if (isCommandTool(ev)) commands += 1;
    else tools += 1;
  }

  return { hasError: failed > 0, failed, commands, tools, thoughts };
}

/** The counts above, as one sentence — in whatever language `t` resolves to.
 * Kept apart from `summarizeActivity` so the counting stays a plain, i18n-free
 * unit (the hook `useTranslations` lives in the component, not here — this
 * function is not itself a hook). */
export function toolGroupLabel(
  summary: ActivitySummary,
  t: (key: string, values?: Record<string, string | number | Date>) => string,
): string {
  const parts: string[] = [];
  if (summary.commands > 0) parts.push(t("toolGroup.commands", { count: summary.commands }));
  if (summary.tools > 0) parts.push(t("toolGroup.tools", { count: summary.tools }));
  if (summary.thoughts > 0) parts.push(t("toolGroup.thoughts", { count: summary.thoughts }));

  // Sentence-cases whatever landed first ("thought" → "Thought"; a leading
  // digit is unaffected), so the label reads as one line either way.
  const joined = parts.join(", ");
  return joined.length > 0 ? joined.charAt(0).toUpperCase() + joined.slice(1) : t("toolGroup.activity");
}

/** The failure as its own words, or null. The failure used to be carried by
 *  colour alone: "35 tools used" with a red triangle read as "the whole run
 *  broke" on the operator's phone (04.09.2026) — it was one `mc review` 400
 *  out of 35, retried and fine. Naming the number turns the alarm back into
 *  information. It stands FIRST in the row and is never cut (user test
 *  21.11.2026: a long label truncated it away). */
export function toolGroupFailed(
  summary: ActivitySummary,
  t: (key: string, values?: Record<string, string | number | Date>) => string,
): string | null {
  return summary.failed > 0 ? t("toolGroup.failed", { count: summary.failed }) : null;
}

/** How long the run took — from its first step to the agent's next step
 *  (`endTs`, see `buildTimelineItems`). A finished duration starts at 1 min
 *  (the task steps' rule); unknown, open or backwards spans say nothing. */
export function activityDuration(
  events: ActivityEvent[],
  endTs: string | null | undefined,
  locale: string,
): string | null {
  if (!endTs || events.length === 0) return null;
  const seconds = secondsBetween(events[0].ts, endTs);
  if (seconds == null || seconds < 60) return null;
  return formatDuration(seconds, locale);
}

function renderChild(ev: ActivityEvent, detailLevel: DetailLevel) {
  return ev.kind === "tool" ? (
    <ToolRow key={ev.toolUseId ?? ev.uuid} ev={ev} detailLevel={detailLevel} />
  ) : (
    <ThinkingRow key={ev.uuid} ev={ev} detailLevel={detailLevel} />
  );
}

export function ToolGroup({
  events,
  detailLevel = "normal",
  endTs = null,
}: {
  events: ActivityEvent[];
  detailLevel?: DetailLevel;
  /** When the agent's next step began — the end of this work (optional). */
  endTs?: string | null;
}) {
  const t = useTranslations("sessions");
  const locale = useLocale();
  const [expanded, setExpanded] = useState(detailLevel === "verbose");
  // Same re-sync as ToolRow/ThinkingRow (review finding I-3): useState reads
  // its initial value once, so a mounted group would never react to the
  // detail level changing under it. Manual clicks in between survive because
  // this effect doesn't depend on `expanded`.
  useEffect(() => {
    setExpanded(detailLevel === "verbose");
  }, [detailLevel]);

  /* A tool that is RUNNING with live output stays visible below a collapsed
     group: "what is it doing right now" must not hide behind a tap. It folds
     back in by itself once its result lands (its live slot is gone then). */
  const streaming = useStreamingToolIds(
    events.map((ev) => (ev.kind === "tool" && ev.result == null ? ev.toolUseId : null)),
  );

  const runningKey = useContext(RunningToolContext);

  if (events.length === 0) return null;

  const summary = summarizeActivity(events);
  const label = toolGroupLabel(summary, t);
  const failed = toolGroupFailed(summary, t);
  // The live group (one of its tools runs right now) shimmers: light moves
  // across its label, the way the Claude app shows work in progress.
  const live =
    streaming.size > 0 ||
    (runningKey != null && events.some((ev) => ev.kind === "tool" && ev.result == null && toolKey(ev) === runningKey));
  const duration = activityDuration(events, endTs, locale);
  // P2: the run's pictures stay visible below a COLLAPSED group — a
  // screenshot must not hide behind "12 tools used". Opened, every row
  // shows its own (never twice).
  const images = events.flatMap((ev) => (ev.kind === "tool" ? (ev.images ?? []) : []));

  return (
    <div className="w-full px-4 md:px-5 py-1" data-testid="tool-group">
      {/* A quiet text line, no frame and no fill (chat elements redesign
          01.12.2026): "3 commands executed, 2 tools used ›". */}
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        aria-expanded={expanded}
        data-live={live ? "true" : undefined}
        className="group flex w-full max-w-full items-center gap-2 rounded-md text-left min-h-11 md:min-h-8 cursor-pointer bg-transparent"
      >
        {/* Signal doctrine: colour is meaning, not emphasis. A failure has
            exactly two carriers — the warning icon and the count — the label
            stays ordinary text. A WARNING, not an error: a failed tool inside
            a run that went on is a partial failure; red is reserved for the
            run itself failing (the agent's own error line). A run without a
            failure has no icon at all (quiet line). */}
        {summary.hasError && (
          <AlertTriangle
            size={13}
            className="shrink-0"
            style={{ color: STATUS_TEXT.warning }}
            data-testid="tool-group-error-icon"
            aria-hidden="true"
          />
        )}
        {/* One line: "N failed · N tools · duration" (user test 21.11.2026).
            The failure is never cut; only the label may shorten (K15). */}
        {failed && (
          <span
            data-testid="tool-group-failed"
            className="shrink-0 text-[13px]"
            style={{ color: STATUS_TEXT.warning }}
          >
            {failed}
            <span aria-hidden="true" style={{ color: C.textMuted }}> ·</span>
          </span>
        )}
        <span
          data-testid="tool-group-label"
          data-shimmer={live ? "true" : undefined}
          className={`min-w-0 truncate text-[13px] ${live ? "text-shimmer" : ""}`}
          style={{ color: C.textMuted }}
        >
          {label}
          {/* The failure was carried by colour and an aria-hidden icon alone,
              which is nothing at all to a screen reader. This puts it into the
              button's accessible name without changing the visual line. */}
          {summary.hasError && <span className="sr-only"> — {t("toolGroup.errorIncluded")}</span>}
        </span>
        {/* Its own span so a long label is cut before the duration is. */}
        {duration && (
          <span className="shrink-0 text-xs tabular-nums" style={{ color: C.textMuted }} data-testid="tool-group-duration">
            · {duration}
          </span>
        )}
        <ChevronRight
          size={13}
          className="shrink-0 transition-transform duration-150 motion-reduce:transition-none"
          style={{
            color: C.textMuted,
            transform: expanded ? "rotate(90deg)" : undefined,
          }}
          aria-hidden="true"
        />
      </button>

      {!expanded && images.length > 0 && (
        <div className="mt-2 ml-3 min-w-0" data-testid="tool-group-images">
          <ToolImages images={images} />
        </div>
      )}

      {(expanded || streaming.size > 0) && (
        // 1px hairline rail instead of a card: the rows stay in the timeline's
        // own rhythm (Flach-Regel — no nested card), the line just says
        // "these belong to the row above".
        <div
          className="mt-1 ml-3.5 pl-1"
          style={{ borderLeft: `1px solid ${C.border}` }}
          data-testid={expanded ? "tool-group-children" : "tool-group-running"}
        >
          {(expanded
            ? events
            : events.filter((ev) => ev.kind === "tool" && !!ev.toolUseId && streaming.has(ev.toolUseId))
          ).map((ev) => renderChild(ev, detailLevel))}
        </div>
      )}
    </div>
  );
}
