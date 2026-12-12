"use client";

/**
 * TaskTimeline — the "Task Flight Recorder".
 *
 * One vertical, chronological list merging every event source the backend
 * already records for a task (status transitions, dispatch/recovery/review
 * activity, comments of all types, and field milestones) — so "why is this
 * task stuck?" is answerable by scrolling once instead of cross-referencing
 * Events + Comments + History separately.
 */

import {
  AlertOctagon,
  AlertTriangle,
  ArrowUpCircle,
  Ban,
  CheckCircle2,
  Eye,
  Flag,
  GitBranch,
  Info,
  LifeBuoy,
  MessageCircle,
  MessageSquare,
  MessagesSquare,
  PlayCircle,
  RefreshCw,
  Send,
  Sparkles,
  Users,
  type LucideIcon,
} from "lucide-react";
import { useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { formatAbsolute, formatAge } from "@/lib/taskDetail/format";
import {
  AGENT_REMINDER_KEY,
  groupTimelineEntries,
  isAgentReminder,
  type TimelineItem,
} from "@/lib/taskDetail/timelineGroups";
import { eventLabel, hasEventLabel, statusReasonText } from "@/lib/taskDetail/eventLabel";
import { timelineTitle } from "@/lib/taskDetail/timelineTitle";
import { readServerI18n, useServerText } from "@/lib/serverText";
import { C } from "@/lib/colors";
import type { TaskTimelineEntry } from "@/lib/types";

// ── Kind → icon/color/label ──────────────────────────────────────────────────

const DEFAULT_META: { icon: LucideIcon; color: string } = { icon: Info, color: C.textMuted };

// `titleKey`: the row title comes from i18n (`tasks.<titleKey>.label`, with
// `.hint` as tooltip) instead of the backend's raw type name.
const KIND_META: Record<string, { icon: LucideIcon; color: string; label?: string; titleKey?: string }> = {
  // Milestones
  created: { icon: Sparkles, color: C.textSecondary },
  dispatched: { icon: Send, color: C.info },
  acked: { icon: PlayCircle, color: C.info },
  blocked: { icon: Ban, color: C.error },

  // TaskEvent
  status_change: { icon: RefreshCw, color: C.accent },

  // ActivityEvent buckets
  dispatch: { icon: Send, color: C.info },
  recovery: { icon: LifeBuoy, color: C.warning, label: "Recovery" },
  review: { icon: Eye, color: C.warning },
  // Approve decision note (backend: comment_types.REVIEW_APPROVED_COMMENT_TYPE)
  // — kept on the card as a record, never delivered to the agent.
  review_approved: { icon: CheckCircle2, color: C.online },
  stuck: { icon: AlertTriangle, color: C.error },
  promote: { icon: ArrowUpCircle, color: C.accent },
  phase: { icon: Flag, color: C.accent },
  subtask: { icon: GitBranch, color: C.textSecondary },
  handoff: { icon: Users, color: C.accent },
  system: { icon: Info, color: C.textMuted },

  // Comment types
  progress: { icon: MessageSquare, color: C.accent },
  blocker: { icon: AlertOctagon, color: C.error, label: "Blocker" },
  feedback: { icon: MessageCircle, color: C.warning },
  checkpoint: { icon: Flag, color: C.accent },
  reflection: { icon: Sparkles, color: C.accent },
  resolution: { icon: CheckCircle2, color: C.online },
  message: { icon: MessageSquare, color: C.textSecondary },
  // The agent's chat answering on the card — shown, but no sign of the run
  // (backend: comment_types.NOT_ACTIVITY_COMMENT_TYPES).
  chat_reply: { icon: MessagesSquare, color: C.textSecondary, titleKey: "chatReply" },
};

function getKindMeta(kind: string): { icon: LucideIcon; color: string; label: string; titleKey?: string } {
  const meta = KIND_META[kind] ?? DEFAULT_META;
  return { ...meta, label: meta.label ?? kind.replace(/_/g, " ") };
}

const SOURCE_LABEL_KEY: Record<TaskTimelineEntry["source"], string> = {
  milestone: "detail.sourceMilestone",
  task_event: "detail.sourceStatus",
  activity_event: "detail.sourceActivity",
  comment: "detail.sourceComment",
};

// ── Row ──────────────────────────────────────────────────────────────────────

function Connector({ isLast }: { isLast: boolean }) {
  return !isLast ? (
    <span className="absolute top-4 bottom-0 left-[5px] w-px" style={{ background: C.border }} />
  ) : null;
}

function Node({ color }: { color: string }) {
  return (
    <span
      className="absolute left-0 top-0.5 flex items-center justify-center w-[11px] h-[11px] rounded-full"
      style={{ background: C.bgBase, border: `1.5px solid ${color}` }}
    />
  );
}

// Server text of an activity row: the backend sends English title/detail
// as the fallback and the words as codes in `meta.detail` — `i18n` for the
// title, `body_i18n` for the body (operator notices). See lib/serverText.
function activityCodes(entry: TaskTimelineEntry): { eventType: string | null; blob: unknown; body: unknown } {
  if (entry.source !== "activity_event") return { eventType: null, blob: null, body: null };
  const meta = entry.meta ?? {};
  const blob = meta.detail ?? null;
  const bodyCode = blob && typeof blob === "object" ? (blob as { body_i18n?: unknown }).body_i18n : null;
  return {
    eventType: typeof meta.event_type === "string" ? meta.event_type : null,
    blob,
    body: bodyCode ? { i18n: bodyCode } : null,
  };
}

function TimelineRow({ entry, isLast }: { entry: TaskTimelineEntry; isLast: boolean }) {
  const t = useTranslations("tasks");
  const serverText = useServerText();
  const locale = useLocale();
  const { icon: Icon, color, titleKey } = getKindMeta(entry.kind);
  // An instruction to the agent: one plain line, not its API commands.
  const agentReminder = isAgentReminder(entry);
  const ownTitle = entry.source === "comment" ? titleKey : undefined;
  const codes = activityCodes(entry);
  // A coded activity without a catalog event label: the code's words, not
  // the English backend title.
  const codedTitle =
    codes.eventType && entry.kind !== "status_change" && !hasEventLabel(t, codes.eventType)
    && readServerI18n(codes.blob)
      ? serverText(codes.blob, entry.title)
      : null;
  const title = agentReminder
    ? eventLabel(t, AGENT_REMINDER_KEY)
    : ownTitle
      ? t(`${ownTitle}.label`)
      : codedTitle ?? timelineTitle(t, entry);
  const detail = agentReminder
    ? null
    : entry.source === "task_event" && entry.detail
      ? statusReasonText(t, entry.detail)
      : codes.body && entry.detail
        ? serverText(codes.body, entry.detail)
        : entry.detail;

  return (
    <div className="relative pl-5" style={{ paddingBottom: isLast ? 0 : 14 }}>
      <Connector isLast={isLast} />
      <Node color={color} />
      <div className="flex items-center gap-1.5">
        <Icon size={11} style={{ color, flexShrink: 0 }} />
        <span
          className="text-xs font-medium truncate"
          style={{ color: C.textPrimary }}
          title={ownTitle ? t(`${ownTitle}.hint`) : undefined}
          data-testid={ownTitle ? `timeline-title-${entry.kind}` : undefined}
        >
          {title}
        </span>
      </div>

      {detail && (
        <div className="mt-1 text-[11px] leading-relaxed" style={{ color: C.textSecondary }}>
          {detail}
        </div>
      )}

      <div className="flex items-center gap-1.5 mt-1 text-[10px] flex-wrap">
        {entry.actor && (
          <span
            className="inline-flex items-center rounded-sm px-1.5 py-0.5"
            style={{ background: C.bgHover, color: C.textSecondary }}
          >
            {entry.actor}
          </span>
        )}
        <span style={{ color: C.textDim }}>{t(SOURCE_LABEL_KEY[entry.source])}</span>
        <span style={{ color: C.textDim }}>·</span>
        <span title={formatAbsolute(entry.ts, locale)} style={{ color: C.textMuted }}>
          {t("detail.ago", { age: formatAge(entry.ts, locale) ?? "—" })}
        </span>
      </div>
    </div>
  );
}

/** One row for a repeated system event: "Blocked reminder ×27 · first … · last …". */
function TimelineGroupRow({
  item,
  isLast,
}: {
  item: Extract<TimelineItem, { type: "group" }>;
  isLast: boolean;
}) {
  const t = useTranslations("tasks");
  const locale = useLocale();
  const [open, setOpen] = useState(false);
  const { icon: Icon, color } = getKindMeta(item.entries[item.entries.length - 1].kind);
  const label = eventLabel(t, item.eventType);

  return (
    <div className="relative pl-5" style={{ paddingBottom: isLast ? 0 : 14 }} data-testid="timeline-group">
      <Connector isLast={isLast} />
      <Node color={color} />
      <div className="flex items-center gap-1.5">
        <Icon size={11} style={{ color, flexShrink: 0 }} />
        <span
          className="text-xs font-medium truncate"
          style={{ color: C.textPrimary }}
          title={hasEventLabel(t, item.eventType) ? undefined : item.eventType}
        >
          {t("detail.repeated", { label, count: item.entries.length })}
        </span>
      </div>
      <div className="flex items-center gap-1.5 mt-1 text-[10px] flex-wrap" style={{ color: C.textMuted }}>
        <span>
          {t("detail.timelineFirstLast", {
            first: formatAge(item.first, locale) ?? "—",
            last: formatAge(item.last, locale) ?? "—",
          })}
        </span>
        <span style={{ color: C.textDim }}>·</span>
        <button
          type="button"
          onClick={() => setOpen((o) => !o)}
          aria-expanded={open}
          className="cursor-pointer hover:underline"
          style={{ color: C.textSecondary }}
        >
          {open ? t("detail.timelineHideEach") : t("detail.timelineShowEach")}
        </button>
      </div>
      {open && (
        <div className="mt-2">
          {[...item.entries].reverse().map((e, i, arr) => (
            <TimelineRow key={`${e.ts}-${i}`} entry={e} isLast={i === arr.length - 1} />
          ))}
        </div>
      )}
    </div>
  );
}

// ── TaskTimeline ─────────────────────────────────────────────────────────────

interface TaskTimelineProps {
  entries: TaskTimelineEntry[];
  isLoading: boolean;
  truncated?: boolean;
}

export function TaskTimeline({ entries, isLoading, truncated }: TaskTimelineProps) {
  const t = useTranslations("tasks");

  if (isLoading) {
    return (
      <div className="min-h-[200px] text-xs" style={{ color: C.textMuted }} aria-busy="true">
        {t("detail.timelineLoading")}
      </div>
    );
  }

  if (entries.length === 0) {
    return (
      <div className="text-xs" style={{ color: C.textMuted }}>
        {t("detail.timelineEmpty")}
      </div>
    );
  }

  // Repeated system events (reminders) collapse into one row, then most
  // recent first — matches every other reverse-chronological list in this
  // panel (Comments, History). No inner scroll box: the panel scrolls.
  const ordered = groupTimelineEntries(entries).reverse();

  return (
    <div>
      {truncated && (
        <div className="mb-2 text-[11px]" style={{ color: C.textMuted }}>
          {t("detail.timelineTruncated", { count: entries.length })}
        </div>
      )}
      <div>
        {ordered.map((item, i) =>
          item.type === "group" ? (
            <TimelineGroupRow key={`group-${item.eventType}`} item={item} isLast={i === ordered.length - 1} />
          ) : (
            <TimelineRow
              key={`${item.entry.source}-${item.entry.kind}-${item.entry.ts}-${i}`}
              entry={item.entry}
              isLast={i === ordered.length - 1}
            />
          ),
        )}
      </div>
    </div>
  );
}
