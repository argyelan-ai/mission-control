"use client";

import { memo, useEffect, useLayoutEffect, useRef } from "react";
import { useLocale, useTranslations } from "next-intl";
import { FileText, Pencil, Terminal, Globe, Bot, Plug, Search, Wrench } from "lucide-react";
import { C, STATUS_TEXT, stepFailedStyle } from "@/lib/colors";
import { maskSecrets, maskTree } from "@/lib/maskSecrets";
import { formatSpan } from "@/lib/taskDetail/stateLine";
import { useNow } from "@/hooks/useNow";
import type { ToolEvent } from "@/lib/chatTypes";
import { LocationChips } from "./LocationChips";
import { ToolDiffView } from "./ToolDiffView";
import { ToolImages } from "./ToolImages";
import { useToolOutput } from "./toolOutputStore";
import { useAnchoredToggle } from "@/hooks/useScrollAnchor";
import { useIsToolRunning } from "./runningTool";
import { splitToolTitle } from "@/lib/toolTitle";
import type { DetailLevel } from "./chatOptions";

/* Claude Code names its tools in PascalCase, omp/ACP in lower case (the
   bridge maps ACP kinds onto omp's names: bash, read, edit, write, grep). */
const TOOL_ICON: Record<string, typeof Wrench> = {
  Read: FileText,
  Edit: Pencil,
  MultiEdit: Pencil,
  Write: Pencil,
  Bash: Terminal,
  WebSearch: Globe,
  WebFetch: Globe,
  Task: Bot,
  read: FileText,
  edit: Pencil,
  write: Pencil,
  bash: Terminal,
  Grep: Search,
  Glob: Search,
  grep: Search,
  find: Search,
};

function iconFor(name: string) {
  // MCP tools carry the server in their name (`mcp__server__tool`).
  return TOOL_ICON[name] ?? (name.startsWith("mcp__") ? Plug : Wrench);
}

/** Within this many px of the bottom counts as "following the tail". */
const TAIL_SLACK_PX = 8;

/**
 * The running command's output so far (ACP live tool output). Terminal
 * colours — it IS terminal output — and terminal layout: lines never wrap
 * (a pytest dot row wrapped into unreadable fragments), the box scrolls
 * sideways INSIDE itself (the page never does), about 11 lines tall.
 * Tail-anchored like a terminal: each snapshot pins the newest line — unless
 * the operator scrolled up to read, then it stays where they are until they
 * scroll back down. `aria-live` stays off on purpose: a screen reader would
 * otherwise read every snapshot twice a second.
 */
function LiveOutput({ text }: { text: string }) {
  const t = useTranslations("sessions.toolCard");
  const ref = useRef<HTMLPreElement>(null);
  const following = useRef(true);
  useLayoutEffect(() => {
    const el = ref.current;
    if (el && following.current) el.scrollTop = el.scrollHeight;
  }, [text]);
  return (
    <pre
      ref={ref}
      data-testid="tool-live-output"
      aria-label={t("liveOutput")}
      onScroll={(e) => {
        const el = e.currentTarget;
        following.current = el.scrollHeight - el.scrollTop - el.clientHeight <= TAIL_SLACK_PX;
      }}
      className="max-h-48 max-w-full overflow-auto scroll-quiet text-xs font-mono p-2 rounded-sm whitespace-pre"
      style={{ background: C.term, color: C.termFg }}
    >
      {maskSecrets(text)}
    </pre>
  );
}

type DetailLevelProp = DetailLevel;

/** The command a command row ran, as text — or null when the call's input
 *  holds no plain command string (then the input shows as JSON). */
export function commandText(detail: Record<string, unknown> | null | undefined): string | null {
  const cmd = detail?.command;
  return typeof cmd === "string" && cmd.trim() ? cmd : null;
}

const sameText = (a: string, b: string) => a.replace(/\s+/g, " ").trim() === b.replace(/\s+/g, " ").trim();

/** Tool output without the blank lines a shell prints before and after it:
 *  an opened row should start with its first real line (K3). */
export function trimBlankLines(text: string): string {
  return text.replace(/^(?:[ \t]*\r?\n)+/, "").replace(/(?:\r?\n[ \t]*)+$/, "");
}

/** A row whose body is fetched on open (task sections, spec A §4.3). */
export interface LazyToolDetail {
  /** The full event once loaded, else null. */
  event: ToolEvent | null;
  loading: boolean;
  load(): void;
  /** The fetch failed: the body says so and offers `retry` (never an empty body). */
  error?: boolean;
  retry?(): void;
}

/** What a task section knows about a tool without a result (spec A §2.2). */
export type ToolRunState = { kind: "running"; since: string | null } | { kind: "noResult" };

/** "running" / "running · for 3 min" — ticks on its own, the row does not. */
function RunningLabel({ since }: { since: string | null }) {
  const tTool = useTranslations("sessions.toolCard");
  const tSteps = useTranslations("sessions.taskSteps");
  const locale = useLocale();
  const now = useNow(30_000);
  const sinceMs = since ? Date.parse(since) : NaN;
  const seconds = Number.isNaN(sinceMs) ? null : (now - sinceMs) / 1000;
  if (seconds != null && seconds >= 60) {
    return <>{tSteps("runningFor", { span: formatSpan(seconds, locale) ?? "" })}</>;
  }
  return <>{tTool("running")}</>;
}

export const ToolRow = memo(function ToolRow({
  ev,
  detailLevel,
  lazyDetail,
  liveOutput = true,
  runningTone: _runningTone = "info",
  statsTone = "status",
  runState = null,
  anchored = false,
  wideIcon: _wideIcon = false,
}: {
  ev: ToolEvent;
  detailLevel: DetailLevelProp;
  /** Body fetched on open; until then a one-line loading text, never `{}`. */
  lazyDetail?: LazyToolDetail;
  /** false (task sections): no live output and no opening by itself — not
   *  on Verbose, not while running (S9). */
  liveOutput?: boolean;
  /** Was the colour of the "running" pulse (info blue in a chat turn,
   *  neutral in a section, S10). The pulse is gone: a running row shimmers
   *  in neutral text tones everywhere (chat elements redesign 01.12.2026),
   *  which is what S10 asked of a section anyway. Kept so callers compile. */
  runningTone?: "info" | "neutral";
  /** Diff numbers in status colours, or muted (a section's steps region, S10). */
  statsTone?: "status" | "muted";
  runState?: ToolRunState | null;
  /** Keep the tapped row in place when it opens (spec A M3). */
  anchored?: boolean;
  /** Was: task sections got a 16 px icon slot (K9, spec A §2.6). Every row
   *  has it now (17.12.2026), so tool, thought and opened body share one text
   *  edge everywhere. Kept so callers compile. */
  wideIcon?: boolean;
}) {
  const t = useTranslations("sessions.toolCard");
  const tSteps = useTranslations("sessions.taskSteps");
  const { open: expanded, setOpen: setExpanded, toggle, ref } = useAnchoredToggle(
    liveOutput && detailLevel === "verbose",
    anchored,
  );
  // useState's initial value is read once, so a mounted row never reacted to
  // detailLevel changing under it (e.g. Normal -> Verbose never expanded
  // an already-rendered row). Re-sync on every detailLevel change; manual
  // clicks in between are untouched since this effect doesn't depend on
  // `expanded` (review finding I-3). A section row never opens by itself.
  useEffect(() => {
    if (liveOutput) setExpanded(detailLevel === "verbose");
  }, [detailLevel, liveOutput, setExpanded]);
  // Not after a failure: that waits for the operator's "Load again" (no loop).
  const needsLoad = !!lazyDetail && expanded && !lazyDetail.event && !lazyDetail.loading && !lazyDetail.error;
  const load = lazyDetail?.load;
  useEffect(() => {
    if (needsLoad) load?.();
  }, [needsLoad, load]);
  const Icon = iconFor(ev.name);
  const isError = ev.status === "error";
  const failed = stepFailedStyle();
  // Live output only while the tool has no result: the result is the truth
  // and replaces it in place (the reducer also drops the slot then).
  const live = useToolOutput(liveOutput && ev.result == null ? ev.toolUseId : null);
  const body: ToolEvent | null = lazyDetail ? lazyDetail.event : ev;
  const diffs = body?.diffs ?? [];
  const locations = body?.locations ?? [];
  const images = ev.images ?? [];
  // The diff says what the edit did — the raw old/new strings (detail) and
  // the tool's echo of the file (result) would say it a second and third
  // time (K3). An error result still shows: it is the only explanation.
  const showDetail = !!body && diffs.length === 0;
  const showResult = !!body && body.result != null && (diffs.length === 0 || isError);
  const running = !!live || runState?.kind === "running";
  // The chat's running tool (ChatView knows it) shimmers even before any
  // live output arrives (chat elements redesign 01.12.2026).
  const chatRunning = useIsToolRunning(ev) && ev.result == null;
  const shimmer = running || chatRunning;
  const parts = splitToolTitle(ev.name, ev.title);
  const verb = parts.verb ? t(`verbs.${parts.verb}`) : maskSecrets(parts.lead);
  const isCommand = parts.verb === "command";
  // Success is quiet (operator decision 17.12.2026): a row that worked shows
  // nothing extra (the ✓ commands had is gone); only a failure gets its marker
  // (the STEP_FAILED_TONE dot, K20) — the run's summary line says it in words.
  // The object can hold a secret (`curl -H "Authorization: Bearer …"`): it is
  // masked here, in the row's tooltip and in every opened body.
  const object = maskSecrets(parts.object);
  const fullTitle = maskSecrets(ev.title);
  // A command row's icon already says "command": the word stays for screen
  // readers only, the command itself leads.
  const verbHidden = isCommand && object !== "";
  const command = body ? commandText(body.detail) : null;
  // An opened row shows its whole title (wrapped). When that title IS the
  // command, the command is not shown a second time below it (K3).
  const commandShownInTitle = command != null && sameText(command, parts.object);

  return (
    <div className="w-full px-4" data-testid="tool-row" data-running={running ? "true" : undefined}>
      <button
        ref={ref as React.RefObject<HTMLButtonElement>}
        type="button"
        onClick={toggle}
        aria-expanded={expanded}
        className={`w-full min-h-11 flex gap-2 text-left bg-transparent border-0 px-0 cursor-pointer ${
          expanded ? "items-start py-3" : "items-center py-0"
        }`}
      >
        {/* A 20 px slot (one title line): the icon stays on the first line
            when an opened title wraps. */}
        <span className="w-4 h-5 shrink-0 flex items-center justify-center" aria-hidden="true">
          <Icon size={14} style={{ color: C.textMuted }} />
        </span>
        {/* Bold verb in the UI language + the object muted (no mono pill);
            mono only where the object is a command (K7). The whole line
            shimmers while the tool runs. */}
        <span
          data-testid="tool-row-title"
          data-shimmer={shimmer ? "true" : undefined}
          className={`min-w-0 leading-5 text-[13px] ${expanded ? "break-words" : "truncate"} ${shimmer ? "text-shimmer" : ""}`}
          title={fullTitle}
        >
          <span
            className={verbHidden ? "sr-only" : "font-medium"}
            style={verbHidden ? undefined : { color: isError ? failed.title : C.textSecondary }}
          >
            {verb}
          </span>
          {object && (
            <>
              {" "}
              <span
                className={isCommand ? "font-mono text-xs" : undefined}
                style={{ color: verbHidden ? C.textSecondary : C.textMuted }}
              >
                {object}
              </span>
            </>
          )}
        </span>


        {/* A task section's step says how long it runs ("running · for
            3 min"); a chat row's running state is its shimmer alone. */}
        {runState?.kind === "running" && (
          <span className="shrink-0 ml-auto text-xs" style={{ color: C.textMuted }}>
            <RunningLabel since={runState.since} />
          </span>
        )}

        {!running && runState?.kind === "noResult" && (
          <span className="shrink-0 ml-auto text-xs" style={{ color: C.textMuted }}>
            {tSteps("noResult")}
          </span>
        )}

        {ev.stats && (
          <span className="shrink-0 flex items-center gap-1.5 ml-auto">
            {ev.stats.additions > 0 && (
              <span
                className="text-[10px] font-mono font-medium"
                style={{ color: statsTone === "muted" ? C.textMuted : STATUS_TEXT.online }}
              >
                +{ev.stats.additions}
              </span>
            )}
            {ev.stats.deletions > 0 && (
              <span
                className="text-[10px] font-mono font-medium"
                style={{ color: statsTone === "muted" ? C.textMuted : STATUS_TEXT.error }}
              >
                −{ev.stats.deletions}
              </span>
            )}
          </span>
        )}

        {isError && (
          <span className="h-5 shrink-0 flex items-center">
            <span
              data-testid="tool-row-error-dot"
              className="inline-block w-1.5 h-1.5 rounded-full"
              style={{ background: failed.dot }}
              role="img"
              aria-label={t("failed")}
            />
          </span>
        )}
      </button>

      {(expanded || live || images.length > 0) && (
        <div className="pb-2 ml-6 space-y-1.5 min-w-0 md:max-w-[76ch]">
          {/* ml-6 = 16 px icon slot + 8 px gap: the opened body starts on the
              title's text edge, on every row kind (K9). */}
          {/* P2: a tool's pictures show without opening the card — seeing
              the screenshot is the point of the call; its JSON stays behind
              the tap. Same left edge as the rest of the card body (K9). */}
          {images.length > 0 && <ToolImages images={images} />}
          {live && <LiveOutput text={live.text} />}
          {expanded && lazyDetail && !body && !lazyDetail.loading && lazyDetail.error ? (
            <p data-testid="tool-row-failed" className="m-0 flex items-center gap-2 text-xs" style={{ color: C.textMuted }}>
              <span>{tSteps("stepLoadFailed")}</span>
              {lazyDetail.retry && (
                <button
                  type="button"
                  onClick={lazyDetail.retry}
                  className="min-h-11 bg-transparent border-0 p-0 cursor-pointer text-xs font-medium"
                  style={{ color: C.textSecondary }}
                >
                  {tSteps("retry")}
                </button>
              )}
            </p>
          ) : (
            expanded &&
            lazyDetail &&
            !body && (
              <p data-testid="tool-row-loading" className="m-0 text-xs" style={{ color: C.textMuted }}>
                {tSteps("loading")}
              </p>
            )
          )}
          {expanded && body && (
            <>
              {/* A command row's input IS the command: shown once, wrapped, in
                  place of a JSON dump that repeated it under two keys. */}
              {locations.length > 0 && <LocationChips paths={locations} />}
              {diffs.map((diff, i) => (
                <ToolDiffView key={`${diff.path ?? ""}:${i}`} diff={diff} multi={diffs.length > 1} />
              ))}
              {showDetail && isCommand && command != null && commandShownInTitle ? null : showDetail && isCommand && command != null ? (
                <pre
                  data-testid="tool-command"
                  className="max-h-[320px] overflow-auto scroll-quiet text-xs font-mono p-2 rounded-sm whitespace-pre-wrap break-words"
                  style={{ background: "var(--color-bg-elevated)", color: C.textMuted, border: `1px solid ${C.border}` }}
                >
                  {maskSecrets(command)}
                </pre>
              ) : showDetail && body.detail != null && (
                <pre
                  className="max-h-[320px] overflow-auto scroll-quiet text-xs font-mono p-2 rounded-sm"
                  style={{ background: "var(--color-bg-elevated)", color: C.textMuted, border: `1px solid ${C.border}` }}
                >
                  {JSON.stringify(maskTree(body.detail), null, 2)}
                </pre>
              )}
              {showResult && (
                <pre
                  data-testid="tool-result"
                  // A finished output wraps: nothing is cut off sideways on the
                  // phone (K3). The RUNNING output above keeps terminal layout.
                  className="max-h-[320px] max-w-full overflow-auto scroll-quiet text-xs font-mono p-2 rounded-sm whitespace-pre-wrap break-words"
                  style={{
                    background: "var(--color-bg-elevated)",
                    color: isError ? failed.resultText : C.textSecondary,
                    border: `1px solid ${isError ? failed.resultBorder : C.border}`,
                  }}
                >
                  {maskSecrets(trimBlankLines(body.result ?? ""))}
                </pre>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
});
