"use client";

/**
 * "Working on <task> -> View" - a quiet row at the top of the agent chat.
 *
 * An ACP agent runs its chat and a task IN PARALLEL, each in its
 * own session. The chat shows only the chat session (backend:
 * ``omp_chat.find_active_session`` follows the chat daemon's pointer); what
 * the task is doing right now belongs in its own view. This row says
 * THAT a task is running, and leads there with one tap -
 * the task detail view already exists (``/tasks?task=<id>``), nothing
 * new is built here.
 *
 * The whole row is the link: 44 px hit area (K11), without a
 * button of its own becoming louder than the chat below (K1).
 */

import Link from "next/link";
import { ChevronRight } from "lucide-react";
import { useTranslations } from "next-intl";
import { C } from "@/lib/colors";

export interface WorkingOn {
  taskId: string;
  title: string;
}

export function WorkingOnRow({ taskId, title }: WorkingOn) {
  const t = useTranslations("sessions");
  return (
    <Link
      href={`/tasks?task=${encodeURIComponent(taskId)}`}
      data-testid="chat-working-on"
      data-region="chat-working-on"
      className="flex items-center gap-2 min-h-11 px-4 border-b shrink-0 text-xs
                 bg-[var(--color-bg-surface)] hover:bg-[var(--color-bg-hover)] transition-colors"
      style={{ borderColor: C.border }}
    >
      <span className="shrink-0" style={{ color: C.textMuted }}>
        {t("workingOn")}
      </span>
      <span className="min-w-0 flex-1 truncate" style={{ color: C.textSecondary }}>
        {title}
      </span>
      <span className="shrink-0 flex items-center gap-1" style={{ color: C.accent }}>
        {t("workingOnOpen")}
        <ChevronRight size={14} aria-hidden />
      </span>
    </Link>
  );
}
