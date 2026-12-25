"use client";

/**
 * The speaker beside copy under a finished answer: read it aloud, stop it,
 * say that it is off or that it failed. The logic is `useReadAloud`.
 */
import { useEffect } from "react";
import { useLocale, useTranslations } from "next-intl";
import { IconPlayerStopFilled, IconVolume, IconVolumeOff } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Spinner } from "@/components/foundation/Indicators";
import { cn } from "@/lib/utils";
import { clock } from "./format";
import { useListening } from "./listening";
import { useReadAloud, type SpeechPlatform } from "./readAloud";
import { browserSpeech } from "./readAloudPlatform";

const STROKE = 1.75;

/** The words of a failure are an announcement, not a second `status` of the row: copy owns that one. */
export interface ReadAloudButtonProps {
  text: string;
  platform?: SpeechPlatform;
  tabIndex?: number;
  /** Says when it reads or loads: its row must stay in sight then. */
  onBusy?: (busy: boolean) => void;
}

export function ReadAloudButton({ text, platform = browserSpeech, tabIndex, onBusy }: ReadAloudButtonProps) {
  const t = useTranslations("conversation.actions");
  const locale = useLocale();
  const { state, time, tap } = useReadAloud({ text, language: locale, platform });
  const listening = useListening();
  const busy = state.kind === "loading" || state.kind === "playing";
  useEffect(() => onBusy?.(busy), [busy, onBusy]);
  const label = t(busy ? "readStop" : state.kind === "off" ? "readOff" : "read");
  const share = time.duration > 0 ? Math.min(1, time.current / time.duration) : 0;
  return (
    <>
      <Button variant="ghost" size="icon-sm" tabIndex={tabIndex} disabled={listening} aria-label={label} title={label} aria-busy={state.kind === "loading" || undefined} className={cn(state.kind === "off" && "text-ui-dim", state.kind === "failed" && "text-ui-destructive")} onClick={tap}>
        {state.kind === "loading" ? <Spinner className="size-3.5" /> : state.kind === "playing" ? <IconPlayerStopFilled aria-hidden className="size-3" /> : state.kind === "off" ? <IconVolumeOff aria-hidden className="size-3.5" stroke={STROKE} /> : <IconVolume aria-hidden className="size-3.5" stroke={STROKE} />}
      </Button>
      {state.kind === "playing" ? (
        <>
          <div role="progressbar" aria-label={t("readProgress")} aria-valuemin={0} aria-valuemax={Math.round(time.duration)} aria-valuenow={Math.round(time.current)} data-testid="read-progress" className="h-0.5 w-32 min-w-6 max-w-32 flex-1 overflow-hidden rounded-full bg-ui-muted">
            <div className="h-full bg-ui-foreground" style={{ width: `${share * 100}%` }} />
          </div>
          <span aria-hidden className="shrink-0 whitespace-nowrap tabular-nums">
            {clock(time.current * 1000)} / {clock(time.duration * 1000)}
          </span>
        </>
      ) : null}
      <span aria-live="polite" data-testid="read-aloud-status" className={state.kind === "failed" ? "text-ui-destructive" : "sr-only"}>
        {state.kind === "off" ? t("readOff") : state.kind === "failed" ? t(state.why === "too_long" ? "readTooLong" : "readFailed") : ""}
      </span>
    </>
  );
}
