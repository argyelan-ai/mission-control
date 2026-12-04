/**
 * UI label for a machine event / approval type ("task.blocked_reminder",
 * "blocker.escalated_to_operator", "visual_review"). Labels are UI text, so
 * they come from i18n (`tasks.detail.event.<slug>`). An unknown type gets the
 * neutral translated `tasks.detail.eventOther` label — never the humanized
 * English key, which read as English words in the German UI ("Missing
 * dispatch attempt id"). Callers can show the raw type as a tooltip
 * (`hasEventLabel` tells them when).
 */

type Translator = ((key: string) => string) & { has: (key: string) => boolean };

/** "task.blocked_reminder" → "blocked_reminder", "blocker.escalated_to_operator" → "blocker_escalated_to_operator". */
export function eventSlug(eventType: string): string {
  return eventType.replace(/^task\./, "").replace(/\./g, "_");
}

export function hasEventLabel(t: Translator, eventType: string): boolean {
  return t.has(`detail.event.${eventSlug(eventType)}`);
}

export function eventLabel(t: Translator, eventType: string): string {
  return hasEventLabel(t, eventType) ? t(`detail.event.${eventSlug(eventType)}`) : t("detail.eventOther");
}

/**
 * The reason of a status step in words (round-7 re-check t1 NICE-2: the
 * timeline read "review_rejection_dispatch_blocked"). A reason code comes
 * from i18n (`tasks.detail.statusReason.<code>`); an unknown code is
 * humanized, never shown raw; free text (an operator's reason) stays.
 */
export function statusReasonText(t: Translator, reason: string): string {
  if (!/^[a-z][a-z0-9]*(_[a-z0-9]+)+$/.test(reason)) return reason;
  const key = `detail.statusReason.${reason}`;
  return t.has(key) ? t(key) : reason.replace(/_/g, " ");
}
