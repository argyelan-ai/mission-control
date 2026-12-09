import type { TaskTimelineEntry } from "@/lib/types";
import { eventLabel, hasEventLabel } from "./eventLabel";
import { statusLabelKey } from "./statusLabels";

/**
 * Row title of a timeline entry in the UI language. The backend sends an
 * English `title` (kept for API clients); the UI rebuilds it from the
 * entry's machine fields wherever the catalog has words for them, and only
 * falls back to the backend title when it has none:
 *  - milestone: `tasks.detail.milestone.<kind>`
 *  - status step (task_event, or the activity mirror `task.status_changed`):
 *    "<from> → <to>" with the translated status labels
 *  - activity_event: the catalog event label (`tasks.detail.event.<slug>`)
 *  - comment: the catalog comment type (`tasks.comment.type.<kind>`)
 * `t` is the `tasks` namespace translator.
 */
type Translator = ((key: string, values?: Record<string, string | number>) => string) & {
  has: (key: string) => boolean;
};

function statusWord(t: Translator, status: unknown): string | null {
  if (typeof status !== "string" || !status) return null;
  const key = statusLabelKey(status);
  return key ? t(key) : null;
}

function transition(t: Translator, from: unknown, to: unknown): string | null {
  const a = statusWord(t, from);
  const b = statusWord(t, to);
  return a && b ? `${a} → ${b}` : null;
}

export function timelineTitle(t: Translator, entry: TaskTimelineEntry): string {
  const meta = entry.meta ?? {};
  switch (entry.source) {
    case "milestone": {
      const key = `detail.milestone.${entry.kind}`;
      return t.has(key) ? t(key) : entry.title;
    }
    case "task_event":
      return transition(t, meta.from_status, meta.to_status) ?? entry.title;
    case "activity_event": {
      const eventType = typeof meta.event_type === "string" ? meta.event_type : null;
      if (entry.kind === "status_change") {
        const detail = (meta.detail ?? {}) as Record<string, unknown>;
        return transition(t, detail.old_status, detail.new_status) ?? entry.title;
      }
      return eventType && hasEventLabel(t, eventType) ? eventLabel(t, eventType) : entry.title;
    }
    case "comment": {
      const key = `comment.type.${entry.kind}`;
      return t.has(key) ? t(key) : entry.title;
    }
    default:
      return entry.title;
  }
}
