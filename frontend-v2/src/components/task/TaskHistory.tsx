"use client";

import { useLocale, useTranslations } from "next-intl";
import { statusReasonText } from "@/lib/taskDetail/eventLabel";
import { statusLabelKey } from "@/lib/taskDetail/statusLabels";
import { timeAgo } from "@/lib/utils";
import { Pill } from "@/components/shared/Pill";
import type { TaskEvent } from "@/lib/types";
import { C, LANE } from "@/lib/colors";

// ── Status colors ────────────────────────────────────────────────────────────

const statusColors: Record<string, string> = {
  inbox: LANE.inbox,
  in_progress: LANE.in_progress,
  review: LANE.review,
  user_test: LANE.user_test,
  waiting: LANE.waiting,
  done: LANE.done,
  blocked: LANE.blocked,
  failed: LANE.failed,
  aborted: LANE.aborted,
};

type Translate = ReturnType<typeof useTranslations>;

/** A status value in words: the catalog label, else the spaced raw value. */
function statusText(t: Translate, status: string | null | undefined): string {
  const key = status ? statusLabelKey(status) : null;
  return key ? t(key) : String(status ?? "—").replace(/_/g, " ");
}

function getTaskEventTitle(t: Translate, event: TaskEvent) {
  if (event.title) return event.title;
  return t("history.statusChanged", {
    from: statusText(t, event.from_status),
    to: statusText(t, event.to_status),
  });
}

// ── TaskHistory ──────────────────────────────────────────────────────────────

interface TaskHistoryProps {
  events: TaskEvent[];
  isLoading: boolean;
}

export function TaskHistory({ events, isLoading }: TaskHistoryProps) {
  const locale = useLocale();
  const t = useTranslations("tasks");
  if (isLoading) {
    return (
      <div className="text-xs" style={{ color: C.textMuted }}>
        {t("history.loading")}
      </div>
    );
  }

  if (events.length === 0) {
    return (
      <div className="text-xs" style={{ color: C.textMuted }}>
        {t("history.empty")}
      </div>
    );
  }

  return (
    <div className="space-y-2">
      {events.map((event) => (
        <div
          key={event.id}
          className="rounded-lg p-3"
          style={{
            backgroundColor: "var(--color-bg-surface)",
            border: `1px solid ${C.border}`,
          }}
        >
          <div className="text-xs font-medium" style={{ color: C.textPrimary }}>
            {getTaskEventTitle(t, event)}
          </div>

          {/* Status transition pills */}
          {event.from_status && event.to_status && (
            <div className="mt-1.5 flex items-center gap-1.5">
              <Pill color={statusColors[event.from_status] ?? C.textMuted} size="sm">
                {statusText(t, event.from_status)}
              </Pill>
              <span className="text-xs" style={{ color: C.textMuted }}>&rarr;</span>
              <Pill color={statusColors[event.to_status] ?? C.textMuted} size="sm">
                {statusText(t, event.to_status)}
              </Pill>
            </div>
          )}

          <div className="flex items-center gap-2 mt-1 text-[11px] flex-wrap">
            <span style={{ color: C.textSecondary }}>
              {event.agent_name || event.changed_by}
            </span>
            <span style={{ color: C.textMuted }}>·</span>
            <span style={{ color: C.textMuted }}>
              {timeAgo(event.created_at, locale)}
            </span>
            {event.reason && (
              <>
                <span style={{ color: C.textMuted }}>·</span>
                <span style={{ color: C.textMuted }}>{statusReasonText(t, event.reason)}</span>
              </>
            )}
          </div>
        </div>
      ))}
    </div>
  );
}
