"use client";

/**
 * GroupRow — a group row for the session rail (desktop) and the
 * mobile list, cut like the existing SessionSidebar rows.
 *
 * Not obvious: `groupChipKind()` only returns the KIND of the chip, never
 * its text — that comes from the i18n catalogue here. That way the
 * English interface cannot even show the German word for "waiting".
 */

import { useTranslations } from "next-intl";
import { splitAttachments } from "@/components/chat/attachments";
import { ChevronRight } from "lucide-react";
import { C } from "@/lib/colors";
import { AvatarStack } from "@/components/groupchat/AvatarStack";
import { groupChipKind } from "@/lib/groupTypes";
import type { GroupChipKind, GroupSummary } from "@/lib/groupTypes";

/** Kind → i18n key. One mapping, in one place. */
const CHIP_KEYS: Record<Exclude<GroupChipKind, "round">, string> = {
  waiting: "chipWaiting",
  paused: "chipPaused",
  done: "chipDone",
  failed: "chipFailed",
};

interface GroupRowProps {
  group: GroupSummary;
  selected: boolean;
  onSelect: (id: string) => void;
  /** Rail = dense desktop column. List = mobile screen with touch height. */
  variant?: "rail" | "list";
}

export function GroupRow({ group, selected, onSelect, variant = "rail" }: GroupRowProps) {
  const t = useTranslations("sessions.groups");
  const stack = variant === "list";

  const last = group.last_message ?? null;
  // Without a last message the goal carries the second line — a freshly
  // created group should never stand there with an empty line.
  // Attachments appear as an `[Attachment: <path>]` line in the text (`mc msg --attach`);
  // the room shows a tile for that — the preview names the file name
  // instead of the storage path.
  const preview = last ? `${last.sender}: ${previewText(last.body)}` : group.goal;

  const chipKind = groupChipKind(group);
  const chipText =
    chipKind === null
      ? null
      : chipKind === "round"
        ? t("chipRound", { current: group.current_round_no, max: group.max_rounds })
        : t(CHIP_KEYS[chipKind]);

  const waiting = group.status === "waiting_gate";
  // Colour carries meaning here, not decoration: bright = wants something from the operator,
  // red = broken, everything else stays a silent grey.
  const chipColor = waiting ? C.accent : group.status === "failed" ? C.error : C.textMuted;

  return (
    <button
      type="button"
      role="option"
      aria-selected={selected}
      onClick={() => onSelect(group.id)}
      className={`flex items-center gap-2.5 text-left w-full transition-colors cursor-pointer ${
        stack ? "px-4 min-h-[52px] py-2" : "px-3 py-2 rounded-sm"
      }`}
      style={{
        background: selected ? C.accentSubtle : "transparent",
        borderTop: stack ? `1px solid ${C.borderSubtle}` : undefined,
      }}
    >
      <AvatarStack members={group.member_avatars ?? []} size={stack ? 22 : 20} />
      <span className="flex-1 min-w-0">
        <span
          className={`block font-medium truncate ${stack ? "text-[14px]" : "text-[13px]"}`}
          style={{ color: selected ? C.textPrimary : C.textSecondary }}
        >
          {group.name}
        </span>
        <span
          className={`block truncate ${stack ? "text-[13px] mt-0.5" : "text-[12px]"}`}
          style={{ color: C.textMuted }}
        >
          {preview}
        </span>
      </span>
      {chipText && (
        <span
          data-testid="group-chip"
          className="shrink-0 flex items-center gap-1 text-[10px] font-mono px-1.5 py-0.5 rounded-sm"
          style={{ color: chipColor, border: `1px solid ${C.border}` }}
        >
          {waiting && (
            <span
              className="h-1.5 w-1.5 rounded-full animate-pulse"
              style={{ background: C.accent }}
              aria-hidden="true"
            />
          )}
          {chipText}
        </span>
      )}
      {stack && (
        <ChevronRight size={15} className="shrink-0" style={{ color: C.textMuted }} aria-hidden="true" />
      )}
    </button>
  );
}

function previewText(body: string): string {
  const parsed = splitAttachments(body);
  return parsed.text || parsed.attachments.map((a) => a.name).join(" · ");
}
