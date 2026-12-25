"use client";

/**
 * One turn of the agent: a header, the chain of its steps, what waits for the
 * operator, the answer. The chain is open while the turn runs and folds when
 * its end arrives — read from the turn entry, nothing else (ADR-117 §2.2).
 */
import { memo, useId, useMemo, useState, type MouseEvent } from "react";
import { useLocale, useTranslations } from "next-intl";
import { IconChevronDown, IconChevronRight, IconCircleCheck, IconFileDiff, IconHandStop, IconPlayerStop, IconAlertCircle } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Divider, Spinner } from "@/components/foundation/Indicators";
import { Dialog } from "@/components/foundation/Overlay";
import { lineDiff } from "@/lib/chatCore/lineDiff";
import { waitedFor, wholeChange, type FileChange } from "@/lib/chatCore/steps";
import type { TurnItem } from "@/lib/chatCore/timeline";
import { cn } from "@/lib/utils";
import { LineButton } from "./LineButton";
import { MessageActions, ignoresTap } from "./MessageActions";
import { Counts, Diff } from "./Diff";
import { Guard } from "./Guard";
import { Prose } from "./Prose";
import { PermissionCard, isAnswerable } from "./PermissionCard";
import { QuestionCard, type AnswerFn } from "./QuestionCard";
import { NoteText, StepRow, stepVerb } from "./StepRow";
import { STEP_ICON } from "./stepIcons";
import { between, duration } from "./format";
import { useHold } from "./useHold";

const STROKE = 1.75;

function useLabel(item: TurnItem, stopping: boolean, stopOpen: boolean, silent: boolean, lost: "connection" | "signIn" | null): string {
  const t = useTranslations("conversation");
  const { turn } = item;
  if (!turn) return "";
  if (turn.status === "running") return stopping ? t("composer.stopping") : stopOpen ? t("turn.stopOpen") : item.waiting.length ? t("composer.waiting") : lost ? t(lost === "connection" ? "turn.cutOff" : "turn.wasWorking") : silent ? t("turn.silent") : item.compacting ? t("turn.compacting") : t("turn.working");
  if (turn.code === "stop_incomplete") return t("turn.stopOpen");
  const ms = turn.beginning === "unknown" ? null : between(turn.began ?? turn.ts, turn.ended_at);
  const key = turn.reason === "cancelled" ? "stopped" : turn.reason === "error" || turn.reason === "interrupted" ? "broken" : "worked";
  if (ms === null) return t(`turn.${key}NoTime`);
  return t(`turn.${key}`, { duration: duration(t, Math.max(0, ms - waitedFor(item.steps, Date.parse(turn.ended_at ?? "")))) });
}

/** `calm`: nothing in the way of the summary (a stop, a question, silence): the blue sign. */
function HeaderIcon({ item, frozen, calm }: { item: TurnItem; frozen: boolean; calm: boolean }) {
  const turn = item.turn!;
  if (turn.status === "running") {
    if (item.waiting.length) return <IconHandStop aria-hidden className="size-3.5" stroke={STROKE} />;
    return frozen ? <span aria-hidden className="mx-1 size-1.5 rounded-full bg-ui-muted-foreground" /> : <Spinner tone={item.compacting && calm ? "info" : "primary"} />;
  }
  const Done = turn.reason === "cancelled" ? IconPlayerStop : turn.reason === "error" || turn.reason === "interrupted" ? IconAlertCircle : IconCircleCheck;
  return <Done aria-hidden className="size-3.5" stroke={STROKE} />;
}

/** What the operator has to know without opening anything: it changed more than
 *  this turn. It stands under the turn, not in its chain. */
const IN_SIGHT = new Set(["agent_ended_by_stop", "memory_cut"]);
/** A summary of the chat changes what the model knows from here on: in sight too. */
const inSight = (s: TurnItem["steps"][number]) => (s.note?.kind === "notice" && IN_SIGHT.has(s.note.code ?? "")) || s.note?.kind === "compaction";

/** In the words of today's chat: what happened, and what it means for the rest. */
function News({ code }: { code: string }) {
  const t = useTranslations("chat.notice");
  return (
    <p data-news={code} className="border-l-2 border-ui-warn/50 py-0.5 pl-3 text-sm text-ui-muted-foreground">
      <span className="font-medium text-ui-foreground">{t(`${code}Label`)}.</span> {t(code)}
    </p>
  );
}

/** How far from the middle of a row a finger still means it: half of 44 px. */
const REACH = 22;

/**
 * The rows stand 28 px apart, too close for a finger. A tap beside a row that
 * opens (on text, on a row that does not open, between two) counts for the
 * nearest one within reach. A tap on a row always means that row.
 */
function openNearest(e: MouseEvent<HTMLElement>) {
  const hit = e.target as Element;
  if (hit.closest("button, a, [data-detail]") || !window.getSelection()?.isCollapsed) return;
  let best: { row: HTMLElement; off: number } | null = null;
  for (const row of e.currentTarget.querySelectorAll<HTMLElement>("button[data-opens]")) {
    const box = row.getBoundingClientRect();
    const off = Math.abs(e.clientY - (box.top + box.height / 2));
    if (off <= REACH && (!best || off < best.off)) best = { row, off };
  }
  best?.row.click();
}

const fileName = (path: string) => path.split("/").pop() || path;

function FilesCard({ files }: { files: FileChange[] }) {
  const t = useTranslations("conversation");
  const changes = useMemo(() => files.map((f) => ({ ...f, whole: wholeChange(f) })), [files]);
  const [first] = changes;
  return (
    <div className="@container rounded-lg hairline bg-ui-card py-1.5 pr-1.5 pl-3">
      {/* Too little room beside the name (a very large font): the button goes below it. */}
      <div className="flex items-center gap-3 @max-[15rem]:flex-wrap">
      <IconFileDiff aria-hidden className="size-4 shrink-0 text-ui-muted-foreground" stroke={STROKE} />
      <div className="min-w-0 flex-1 @max-[15rem]:basis-3/4">
        <div className="text-sm">{t("files.changed", { count: files.length })}</div>
        <div className="flex gap-1.5 text-xs text-ui-muted-foreground">
          <span className="truncate font-mono">{files.map((f) => fileName(f.path)).join(", ")}</span>
          {files.length === 1 && first.whole ? <span className="shrink-0"><Counts stats={first.whole} /></span> : null}
        </div>
      </div>
      <Dialog title={t("files.title")} className="md:w-[680px]" trigger={<LineButton size="md">{t("files.view")}</LineButton>}>
        <div className="flex flex-col gap-4">
          {changes.map((f) => (
            <section key={f.path} className="flex flex-col gap-2">
              <h3 className="flex gap-2 text-xs">
                <span className="min-w-0 flex-1 font-mono wrap-anywhere">{f.path}</span>
                <span className="shrink-0 text-ui-muted-foreground">{f.whole ? <Counts stats={f.whole} /> : t("files.edits", { count: f.edits.length })}</span>
              </h3>
              {(f.whole ? [f.whole] : f.edits.flatMap((e) => lineDiff(e) ?? [])).map((d, i) => <Diff key={i} diff={d} cut={t("step.cut")} />)}
            </section>
          ))}
        </div>
      </Dialog>
      </div>
    </div>
  );
}

interface TurnProps {
  item: TurnItem;
  /** Nothing may look as if it moved: no connection, or `silent`. */
  frozen: boolean;
  /** Nothing new can come: what stands here is as of then. */
  lost: "connection" | "signIn" | null;
  /** Nobody has heard of this turn for a while. */
  silent: boolean;
  stopping: boolean;
  /** A stop went out, and nobody knows whether it arrived. */
  stopOpen: boolean;
  /** The first entry that came in while the connection was gone. */
  away: { firstKey: string; label: string } | null;
  /** The reader is not at the end: nothing may fold away under their eyes. */
  isReading: () => boolean;
  onAnswer: AnswerFn;
  /** The question the message field answers. */
  fieldQuestion: string | null;
  /** This is the newest finished answer: its action row is always shown. */
  latest?: boolean;
}

export const Turn = memo(function Turn({ item, frozen, lost, stopping, stopOpen, silent, away, isReading, onAnswer, fieldQuestion, latest = false }: TurnProps) {
  const t = useTranslations("conversation");
  const { turn } = item;
  const steps = item.steps.filter((s) => !inSight(s));
  const news = item.steps.filter(inSight);
  const running = turn?.status === "running";
  const [choice, setChoice] = useState<boolean | null>(null);
  const [actionsOpen, setActionsOpen] = useState(false);
  const [was, setWas] = useState(running);
  if (was !== running) {
    setWas(running);
    setChoice(!running && isReading() ? (choice ?? true) : null);
  }
  const open = !turn || (choice ?? running);
  const id = useId();
  const hold = useHold();
  // Many turns say the same: the time tells them apart, for who only hears them.
  const locale = useLocale();
  const at = new Date(turn?.ts ?? item.at.ts ?? 0).toLocaleString(locale === "de" ? "de-CH" : "en-GB", { day: "numeric", month: "long", hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const label = useLabel(item, stopping, stopOpen, silent, lost);

  // An open question stands in its card.
  const done = steps.filter((s) => s.status !== "waiting");
  const kinds = [...new Set(done.map((s) => s.kind))].slice(0, 3);
  const rest = done.length - kinds.length;
  const words = [...new Set(done.flatMap((s) => stepVerb(s) ?? []))].map((v) => t(`verb.${v}`)).join(", ");
  const calm = !stopping && !stopOpen && !silent && !lost;
  // The line above the field says it already, with the clock.
  const saidBelow = running && !!item.compacting && calm && !item.waiting.length && !done.length;
  const newStep = away ? steps.findIndex((s) => s.key === away.firstKey) : -1;
  const newAnswer = away ? item.answers.findIndex((a) => a.key === away.firstKey) : -1;
  // Inside a folded chain the line cannot be seen: it moves above the turn.
  const above = newStep === 0 || (newStep > 0 && !open);
  const answerText = item.answers.map((a) => a.text).join("\n\n");
  const toggleActions = (e: MouseEvent<HTMLDivElement>) => {
    if (!running && !ignoresTap(e)) setActionsOpen((wasOpen) => !wasOpen);
  };

  return (
    <section data-turn={item.turnId ?? ""} data-quote-message data-status={turn?.status} aria-label={label ? `${label} · ${at}` : undefined} className="flex flex-col gap-4 md:[article+&]:pt-8">
      {away && above ? <Divider>{away.label}</Divider> : null}
      {turn || steps.length ? (
        <div className="flex flex-col">
          {turn?.trigger === "harness" ? <p className="pb-1 text-xs text-ui-muted-foreground">{t("turn.byItself")}</p> : null}
          {turn && !saidBelow ? (
            <button
              type="button"
              aria-expanded={done.length ? open : undefined}
              aria-controls={done.length ? id : undefined}
              disabled={!done.length}
              onClick={(e) => hold(e.currentTarget, () => setChoice(!open))}
              className={cn("-ml-1.5 flex min-h-8 w-fit max-w-full items-center gap-2 rounded-md px-1.5 text-left text-sm touch:min-h-11", done.length > 0 && "hover:bg-ui-muted", item.waiting.length ? "text-ui-warn" : running ? "text-ui-foreground" : "text-ui-muted-foreground")}
            >
              <HeaderIcon item={item} frozen={frozen} calm={calm} />
              <span className="min-w-0">{label}</span>
              <span className="sr-only"> · {at}</span>
              {done.length ? (
                <>
                  {open ? <IconChevronDown aria-hidden className="size-3.5 text-ui-muted-foreground" stroke={STROKE} /> : <IconChevronRight aria-hidden className="size-3.5 text-ui-muted-foreground" stroke={STROKE} />}
                  <span className="sr-only"> · {t("turn.steps", { count: done.length })}{words ? `: ${words}` : ""}</span>
                  {/* The longer sentence needs the room: beside it there would be a hole.
                      And with very large letters the words come first. */}
                  <span aria-hidden className={cn("ml-1 flex items-center gap-1.5 text-ui-muted-foreground", lost && running && "hidden", "[@container_view_(max-width:14rem)]:hidden")}>
                    {kinds.map((k) => {
                      const KindIcon = STEP_ICON[k];
                      return <KindIcon key={k} className="size-3.5" stroke={STROKE} />;
                    })}
                    {rest > 0 ? <span className="text-xs tabular-nums">+{rest}</span> : null}
                  </span>
                </>
              ) : null}
            </button>
          ) : turn ? null : (
            <p className="pb-1 text-xs text-ui-muted-foreground">{t("earlier")}</p>
          )}
          {done.length ? (
            <div id={id} hidden={!open} className="mt-1">
              {open ? (
                <ol className="relative flex flex-col" onClick={openNearest}>
                  <li aria-hidden className="absolute top-3.5 bottom-3.5 left-2.5 w-px -translate-x-1/2 bg-ui-border" />
                  {/* While its card is open below, the question does not stand here too. */}
                  {steps.map((s, i) => s.status === "waiting" ? null : [
                    away && i === newStep && !above ? <li key="away" className="relative z-10 bg-ui-background"><Divider>{away.label}</Divider></li> : null,
                    <Guard key={s.key} of={s} instead={<li className="py-1 pl-7.5 text-sm text-ui-muted-foreground">{t("broken.part")}</li>}><StepRow step={s} frozen={frozen} /></Guard>,
                  ])}
                </ol>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}
      {news.map((s) => (s.note?.kind === "compaction" ? <p key={s.key} data-news="compaction" className="text-sm text-ui-muted-foreground"><NoteText note={s.note} /></p> : <News key={s.key} code={(s.note as { code: string }).code} />))}
      {steps.some((s) => s.request?.undelivered) ? <p className="text-sm text-ui-warn">{t("step.undelivered")}</p> : null}
      {item.waiting.map((w) => (isAnswerable(w.request) || w.request.plan_approval ? <Guard key={w.key} of={w.request} instead={<p className="text-sm text-ui-muted-foreground">{t("broken.part")}</p>}><QuestionCard id={w.key} inField={w.key === fieldQuestion} request={w.request} onAnswer={onAnswer} /></Guard> : <Guard key={w.key} of={w.request} instead={<p className="text-sm text-ui-muted-foreground">{t("broken.part")}</p>}><PermissionCard id={w.key} request={w.request} onAnswer={onAnswer} /></Guard>))}
      {away && newAnswer >= 0 ? <Divider>{away.label}</Divider> : null}
      {/* The growing text has the key of its entry, so the stored one takes over in place. */}
      {item.answers.map((a, i) => {
        const last = i === item.answers.length - 1;
        return (
          <Guard key={a.key} of={a.text} instead={<p className="text-sm text-ui-muted-foreground">{t("broken.part")}</p>}>
            {/* The same frame while it grows and after: another one would build the whole answer anew at its end. */}
            <div className="group/said flex min-w-0 flex-col gap-1" onClick={toggleActions}>
              <Prose text={a.text} growing={a.growing} />
              {last && !running ? <MessageActions text={answerText} at={turn?.ended_at ?? item.at.ts ?? null} side="left" shown={latest || actionsOpen} quote read /> : null}
            </div>
          </Guard>
        );
      })}
      {!running && item.files.length ? <FilesCard files={item.files} /> : null}
    </section>
  );
});
