"use client";

/**
 * The visible parts of dictation: the microphone, the row inside the field
 * while it records, writes or keeps a recording, the words of its buttons and
 * the one line above the field. The logic is `useDictation`.
 */
import { useLayoutEffect, useRef, useSyncExternalStore } from "react";
import { useTranslations } from "next-intl";
import { IconAlertCircle, IconMicrophone, IconMicrophoneOff } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { LiveDot, Spinner } from "@/components/foundation/Indicators";
import { useNow } from "@/hooks/useNow";
import { cn } from "@/lib/utils";
import { clock } from "./format";
import { LineButton } from "./LineButton";
import { PAUSE_LIMIT_MS, type Dictation, type Line, type Why } from "./useDictation";

const STROKE = 1.75;
/** A line that is a problem is yellow; the others only say what happened. */
const WARN: ReadonlySet<Line> = new Set(["off", "denied", "insecure", "unsupported", "nomic", "keyMissing", "keyRefused", "quota", "unreachable", "busy"]);
/** The microphone stays grey, and a tap asks again. */
const GREY: ReadonlySet<Line> = new Set(["off", "denied", "insecure", "unsupported", "nomic", "keyMissing", "keyRefused", "quota"]);

export function MicButton({ dict }: { dict: Dictation }) {
  const t = useTranslations("conversation.dictation");
  const blocked = dict.line === "denied";
  const grey = dict.line !== null && GREY.has(dict.line);
  const label = t(blocked ? "micBlocked" : dict.line === "off" ? "micOff" : "mic");
  return (
    <Button variant="ghost" size="icon" aria-label={label} title={label} aria-busy={dict.state.kind === "checking" || undefined} aria-disabled={grey || undefined} className={cn(grey && "text-ui-dim")} onClick={dict.tap}>
      {blocked ? <IconMicrophoneOff aria-hidden stroke={STROKE} /> : <IconMicrophone aria-hidden stroke={STROKE} />}
    </Button>
  );
}

function Levels({ dict }: { dict: Dictation }) {
  const levels = useSyncExternalStore(dict.meter.subscribe, dict.meter.get, dict.meter.get);
  return (
    <div aria-hidden className="flex h-8 min-w-0 flex-1 items-center justify-start gap-0.5 overflow-hidden">
      {levels.map((v, i) => (
        <span key={i} className={cn("w-[3px] shrink-0 rounded-full", i >= levels.length - 3 ? "bg-ui-foreground" : "bg-ui-muted-foreground/60")} style={{ height: 3 + Math.round(v * 21) }} />
      ))}
    </div>
  );
}

function Elapsed({ since }: { since: number }) {
  const now = useNow(500);
  return <span className="text-sm tabular-nums">{clock(Math.max(0, now - since))}</span>;
}

/** What stands between the words and the buttons of the field. */
export function DictationRow({ dict }: { dict: Dictation }) {
  const t = useTranslations("conversation.dictation");
  const s = dict.state;
  if (s.kind === "recording")
    return (
      <div data-region="dictation" className="flex items-center gap-2 px-4 pb-1 text-ui-foreground">
        <LiveDot className="size-1.5" />
        <Elapsed since={s.startedAt} />
        {/* A cloud recogniser is named while it listens: the sound leaves the house. */}
        {s.where === "cloud" && s.provider ? (
          <span data-testid="dictation-recogniser" className="shrink-0 rounded-full px-2 py-0.5 text-xs text-ui-muted-foreground hairline">
            {t.has(`recogniser.${s.provider}`) ? t(`recogniser.${s.provider}`) : s.provider}
          </span>
        ) : null}
        <Levels dict={dict} />
      </div>
    );
  if (s.kind === "writing")
    return (
      <div data-region="dictation" className="flex items-center gap-2 px-4 pb-1 text-sm text-ui-muted-foreground">
        <Spinner />
        {t("writing")}
      </div>
    );
  if (s.kind === "kept")
    return (
      <div data-region="dictation" className="flex items-center gap-2 px-4 pb-1 text-sm text-ui-muted-foreground">
        <IconMicrophone aria-hidden className="size-4 shrink-0" stroke={STROKE} />
        <span className="truncate tabular-nums">{t("kept", { clock: clock(s.recording.durationMs) })}</span>
      </div>
    );
  return null;
}

/** The buttons that take the place of the field's own while dictating. */
export function DictationActions({ dict }: { dict: Dictation }) {
  const t = useTranslations("conversation.dictation");
  const s = dict.state;
  if (s.kind === "idle" || s.kind === "checking") return null;
  const mayRetry = s.kind === "kept" && s.why !== "too_long";
  // Live words are already in the field: keeping them is the main way on.
  const placed = s.kind === "kept" && !!s.piece;
  return (
    <>
      <Button variant="ghost" size="md" className="touch:min-h-11" onClick={dict.discard}>{t("discard")}</Button>
      {s.kind === "recording" ? (
        <Button variant="primary" size="md" className="ml-1 rounded-full px-4 touch:min-h-11" onClick={dict.done}>{t("done")}</Button>
      ) : placed ? (
        <>
          <Button variant="ghost" size="md" className="touch:min-h-11" onClick={dict.retry}>{t("again")}</Button>
          <Button variant="primary" size="md" className="ml-1 rounded-full px-4 touch:min-h-11" onClick={dict.keep}>{t("keep")}</Button>
        </>
      ) : mayRetry ? (
        <Button variant="secondary" size="md" className="ml-1 touch:min-h-11" onClick={dict.retry}>{t(s.why === "interrupted" ? "writeIt" : "retry")}</Button>
      ) : null}
    </>
  );
}

const WORDS: Record<Line, string> = {
  smoothed: "smoothed",
  original: "original",
  slow: "slow",
  off: "off",
  denied: "denied",
  insecure: "insecure",
  unsupported: "unsupported",
  nomic: "noMic",
  silence: "silence",
  limit: "limit",
  keyMissing: "keyMissing",
  keyRefused: "keyRefused",
  quota: "quota",
  unreachable: "unreachable",
  busy: "busy",
  pause: "pause",
};
const KEPT: Record<Why, string> = { failed: "failed", network: "offline", too_long: "tooLong", interrupted: "interrupted", lost: "lost" };
/** A live connection that ended with a reason of its own. */
const LOST: Record<string, string> = { key_refused: "lostKey", quota_used_up: "lostQuota", service_busy: "lostBusy", time_limit: "lostLimit", unconfirmed: "lostUnconfirmed" };

function keptKey(s: Extract<Dictation["state"], { kind: "kept" }>): string {
  if (s.why === "lost") return LOST[s.reason ?? ""] ?? "lost";
  // Interrupted while live: the words are in the field already.
  if (s.why === "interrupted" && s.piece) return "interruptedLive";
  return KEPT[s.why];
}

/** The one line above the field: what happened, and the one tap that goes with it. */
export function DictationLine({ dict, row }: { dict: Dictation; row: string }) {
  const t = useTranslations("conversation.dictation");
  const s = dict.state;
  const kept = s.kind === "kept" ? keptKey(s) : null;
  const n = dict.recogniser ?? "";
  const recogniserName = n && t.has(`recogniser.${n}`) ? t(`recogniser.${n}`) : n;
  const key = kept ?? (dict.line ? WORDS[dict.line] : null);
  if (!key) return null;
  const warn = kept !== null || (dict.line !== null && WARN.has(dict.line));
  const button = !kept && dict.canToggle && (dict.line === "smoothed" || dict.line === "original") ? (dict.line === "smoothed" ? "showOriginal" : "useSmoothed") : null;
  return (
    <div className={row}>
      <div role="status" className={cn("flex min-h-8 flex-wrap items-center gap-x-2 px-2 pt-0.5 pb-2 text-xs md:px-1", warn ? "text-ui-warn" : "text-ui-muted-foreground")}>
        {warn ? <IconAlertCircle aria-hidden className="size-3.5 shrink-0" stroke={STROKE} /> : null}
        <span className="min-w-0 flex-1 basis-40">{t(key, { minutes: dict.limitMinutes ?? 10, seconds: PAUSE_LIMIT_MS / 1000, name: recogniserName })}</span>
        {button ? <LineButton onClick={dict.toggle}>{t(button)}</LineButton> : null}
      </div>
    </div>
  );
}

/** Said aloud once per change; it stays empty (and silent) while nobody dictates. */
export function DictationAnnounce({ dict }: { dict: Dictation }) {
  const t = useTranslations("conversation.dictation");
  const k = dict.state.kind;
  return <span role="status" className="sr-only">{k === "recording" ? t("recordingNow") : k === "writing" ? t("writing") : dict.inserted ? t("inserted") : ""}</span>;
}

/** Is the live text on screen? Only flips when it starts or ends, not with every word. */
export function useLiveOn(dict: Dictation): boolean {
  return useSyncExternalStore(dict.liveText.subscribe, () => dict.liveText.get() !== null, () => false);
}

/**
 * The field while the live text runs: the draft with the spoken words at the
 * caret, firm in the normal colour, still-uncertain in grey. It looks like the
 * field (same box, same type) and takes its place; nothing is written into the
 * draft until Done. It grows with the words and stays at the end.
 */
export function LiveMirror({ dict, maxRows, className }: { dict: Dictation; maxRows: number; className: string }) {
  const v = useSyncExternalStore(dict.liveText.subscribe, dict.liveText.get, () => null);
  const box = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    const line = parseFloat(getComputedStyle(el).lineHeight) || 24;
    el.style.maxHeight = `${Math.max(line, Math.min(line * maxRows, (window.visualViewport?.height ?? window.innerHeight) * 0.35))}px`;
    // At the end, without the page moving: only this box scrolls.
    el.scrollTop = el.scrollHeight;
  });
  if (!v) return null;
  return (
    <div ref={box} aria-hidden data-region="live-text" className={cn(className, "overflow-y-auto whitespace-pre-wrap [overflow-wrap:anywhere] [scrollbar-width:none]")}>
      {v.before}
      {v.firm}
      <span className="text-ui-muted-foreground">{v.grey}</span>
      <span className="inline-block h-[1.1em] w-px translate-y-[0.2em] bg-ui-foreground" />
      {v.after}
    </div>
  );
}
