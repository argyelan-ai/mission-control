"use client";

/**
 * AvatarStack — overlapping member avatars of a group (Discord pattern).
 *
 * Strictly achromatic: no member gets a colour of its own, the group can only be
 * told apart via icon + name. Not obvious: <EntityIcon>
 * sets `aria-hidden`, so the stack would be completely mute for screen readers —
 * that is why the container carries role="img" and lists ALL names in the label, even
 * those hidden behind the "+N" circle.
 */

import { useTranslations } from "next-intl";
import { C } from "@/lib/colors";
import { EntityIcon } from "@/components/shared/EntityIcon";

interface AvatarStackProps {
  members: { id: string; emoji: string | null; name: string }[];
  /** How many circles are fully labelled; the rest moves into "+N". */
  max?: number;
  /** Edge length of a circle in px. */
  size?: number;
}

export function AvatarStack({ members, max = 3, size = 20 }: AvatarStackProps) {
  const t = useTranslations("sessions.groups");

  // No member = no placeholder: an empty group should not make the row
  // wider by a pointless circle.
  if (members.length === 0) return null;

  const visible = members.slice(0, max);
  const rest = members.length - visible.length;

  const circle: React.CSSProperties = {
    width: size,
    height: size,
    background: C.bgElevated,
    border: `1px solid ${C.border}`,
    color: C.textSecondary,
  };

  return (
    <span
      role="img"
      aria-label={members.map((m) => m.name).join(", ")}
      className="flex items-center shrink-0"
    >
      {visible.map((m, i) => (
        <span
          key={m.id}
          data-testid="avatar-stack-item"
          className={`flex items-center justify-center rounded-full ${i > 0 ? "-ml-2" : ""}`}
          style={circle}
        >
          <EntityIcon value={m.emoji} size={Math.round(size * 0.7)} />
        </span>
      ))}
      {rest > 0 && (
        <span
          data-testid="avatar-stack-more"
          className="flex items-center justify-center rounded-full -ml-2 font-mono leading-none"
          style={{
            ...circle,
            color: C.textMuted,
            // Scales with the circle size, but never below the legibility limit.
            fontSize: Math.max(9, Math.round(size * 0.45)),
          }}
        >
          {t("membersMore", { count: rest })}
        </span>
      )}
    </span>
  );
}
