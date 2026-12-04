/**
 * The chat view's two display options, split out of ChatView so both the
 * desktop header and the mobile options sheet can import them without a
 * module cycle (ChatView renders the sheet, so the sheet must not import
 * ChatView). ChatView re-exports all four names — existing importers
 * (sessions/page.tsx, tests) keep working unchanged.
 *
 * The lists carry NO finished labels, but catalog keys:
 * a module without React cannot call `useTranslations`, and a German label built
 * in here would otherwise land in the middle of the English
 * default UI (review finding PR #331). Resolution happens only where
 * gerendert wird — `t(labelKey)` im Namensraum `sessions`.
 */

/** How much of the transcript's machinery to show. `answer` = only the
 *  operator's messages and the agent's last reply per turn (questions and
 *  errors stay visible in every level, `detailLevelFilter.ts`). */
export type DetailLevel = "answer" | "compact" | "normal" | "verbose";

export const DETAIL_LEVELS: { key: DetailLevel; labelKey: string }[] = [
  { key: "answer", labelKey: "detailAnswer" },
  { key: "compact", labelKey: "detailCompact" },
  { key: "normal", labelKey: "detailNormal" },
  { key: "verbose", labelKey: "detailVerbose" },
];

/** What occupies the center column: the parsed chat, or the raw tmux pane. */
export type CenterView = "chat" | "terminal";

export const CENTER_VIEWS: { key: CenterView; labelKey: string }[] = [
  { key: "chat", labelKey: "chat" },
  { key: "terminal", labelKey: "terminal" },
];
