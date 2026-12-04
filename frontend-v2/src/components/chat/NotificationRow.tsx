"use client";

/**
 * A background notification from the CLI as a slim row.
 *
 * It is shown ONLY if it belongs to no tool call in the history —
 * i.e. for background commands. Notifications about a subagent move into
 * its card (see `notificationsByTool`) so that the same statement does not
 * stand twice next to each other.
 *
 * What the CLI sends is a wall of identifiers and a host path. Here
 * only what a human needs of it is shown: what happened and how it
 * turned out. The backend does not even pass the path through.
 */

import { CheckCircle2, XCircle } from "lucide-react";
import { useTranslations } from "next-intl";
import { C, STATUS } from "@/lib/colors";
import type { NotificationEvent } from "@/lib/chatTypes";

export function NotificationRow({ ev }: { ev: NotificationEvent }) {
  const t = useTranslations("sessions");
  const failed = ev.status === "failed";
  const Icon = failed ? XCircle : CheckCircle2;

  return (
    <div className="w-full px-4 md:px-5 py-1">
      <div className="flex items-center gap-2 text-[12px]" style={{ color: C.textMuted }}>
        <Icon size={12} className="shrink-0" style={{ color: failed ? STATUS.error : C.textMuted }} />
        <span className="truncate">
          {ev.summary ?? (failed ? t("notificationFailed") : t("notificationDone"))}
        </span>
      </div>
    </div>
  );
}
