"use client";

/**
 * The visible parts of dictation: the microphone, the row inside the field
 * while it records, writes or keeps a recording, the words of its buttons and
 * the one line above the field. The logic is `useDictation`.
 */
import { useSyncExternalStore } from "react";
import { useTranslations } from "next-intl";
import { IconAlertCircle, IconMicrophone, IconMicrophoneOff } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { LiveDot, Spinner } from "@/components/foundation/Indicators";
import { useNow } from "@/hooks/useNow";
import { cn } from "@/lib/utils";
import { clock } from "./format";
import { LineButton } from "./LineButton";
import type { Dictation, Line, Why } from "./useDictation";

const STROKE = 1.75;
/** A line that is a problem is yellow; the others only say what happened. */
const WARN: ReadonlySet<Line> = new Set(["off", "denied", "insecure", "unsupported", "nomic"]);
/** The microphone stays grey, and a tap asks again. */
const GREY: ReadonlySet<Line> = new Set(["off", "denied", "insecure", "unsupported", "nomic"]);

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
  return (
    <>
      <Button variant="ghost" size="md" className="touch:min-h-11" onClick={dict.discard}>{t("discard")}</Button>
      {s.kind === "recording" ? (
        <Button variant="primary" size="md" className="ml-1 rounded-full px-4 touch:min-h-11" onClick={dict.done}>{t("done")}</Button>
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
};
const KEPT: Record<Why, "failed" | "offline" | "tooLong" | "interrupted"> = { failed: "failed", network: "offline", too_long: "tooLong", interrupted: "interrupted" };

/** The one line above the field: what happened, and the one tap that goes with it. */
export function DictationLine({ dict, row }: { dict: Dictation; row: string }) {
  const t = useTranslations("conversation.dictation");
  const s = dict.state;
  const kept = s.kind === "kept" ? KEPT[s.why] : null;
  const key = kept ?? (dict.line ? WORDS[dict.line] : null);
  if (!key) return null;
  const warn = kept !== null || (dict.line !== null && WARN.has(dict.line));
  const button = !kept && dict.canToggle && (dict.line === "smoothed" || dict.line === "original") ? (dict.line === "smoothed" ? "showOriginal" : "useSmoothed") : null;
  return (
    <div className={row}>
      <div role="status" className={cn("flex min-h-8 flex-wrap items-center gap-x-2 px-2 pt-0.5 pb-2 text-xs md:px-1", warn ? "text-ui-warn" : "text-ui-muted-foreground")}>
        {warn ? <IconAlertCircle aria-hidden className="size-3.5 shrink-0" stroke={STROKE} /> : null}
        <span className="min-w-0 flex-1 basis-40">{t(key, { minutes: dict.limitMinutes ?? 10 })}</span>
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
