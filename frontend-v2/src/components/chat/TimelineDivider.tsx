"use client";

/**
 * TimelineDivider — the one quiet shape for "something happened between two
 * parts of the conversation": a new conversation, a restart, a model switch.
 *
 * Hairline · muted phrase · hairline, centred, no box and no fill — the look
 * `SessionDivider` ("Back in chat", taskSteps/TaskSection.tsx) already had
 * (chat elements audit 01.12.2026, 1.1/1.2/1.4). An optional second line
 * below carries the sentence and a link in muted text.
 *
 * Colour only where it is a state (K6): `dot` puts one small status dot in
 * front of the phrase (a notice that changes what runs), never a frame.
 */
import type { ReactNode } from "react";
import { C } from "@/lib/colors";
import { TIMELINE_CARD_GUTTER } from "./timelineCard";

export function TimelineDivider({
  label,
  sub,
  dot,
  testId,
  role = "status",
  data,
}: {
  /** The phrase on the line ("New conversation · 20:18"). */
  label: ReactNode;
  /** Optional muted line below: the sentence, a link. */
  sub?: ReactNode;
  /** A status colour for one small dot before the phrase. */
  dot?: string;
  testId?: string;
  role?: "status" | "alert" | "separator";
  /** `data-*` attributes for the outer element (code, kind). */
  data?: Record<`data-${string}`, string | undefined>;
}) {
  return (
    <div className={TIMELINE_CARD_GUTTER}>
      <div data-testid={testId} role={role} className="py-1" {...data}>
        <div className="flex items-center gap-3 text-xs" data-testid={testId ? `${testId}-line` : undefined}>
          <span aria-hidden="true" className="h-px min-w-4 flex-1" style={{ background: C.borderSubtle }} />
          <span className="flex min-w-0 items-center gap-1.5" style={{ color: C.textMuted }}>
            {dot && (
              <span
                data-testid={testId ? `${testId}-dot` : undefined}
                aria-hidden="true"
                className="inline-block h-1.5 w-1.5 shrink-0 rounded-full"
                style={{ background: dot }}
              />
            )}
            <span className="min-w-0 text-center">{label}</span>
          </span>
          <span aria-hidden="true" className="h-px min-w-4 flex-1" style={{ background: C.borderSubtle }} />
        </div>
        {sub && (
          <div className="mt-1 text-center text-xs break-words" style={{ color: C.textMuted }}>
            {sub}
          </div>
        )}
      </div>
    </div>
  );
}
