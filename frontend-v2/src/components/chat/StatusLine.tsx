"use client";

/**
 * StatusLine — one truthful line above the chat composer, driven by the
 * tailer's `state` event (A6 pane-state probe) plus the stream's own
 * connection health.
 *
 * Truthful-status principle: if we don't actually know the agent's state —
 * status "unknown" from the probe, or the SSE stream itself disconnected —
 * this never guesses a plausible-looking status. It says so and points at
 * the terminal, the one place that can't lie.
 */
import { useEffect, useState, type ReactNode } from "react";
import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";

import { C, STATUS, STATUS_TEXT } from "@/lib/colors";
import type { ChatAliveness, StateEvent } from "@/lib/chatTypes";
import { capitalize } from "@/lib/taskDetail/stateLine";
import { parseTs } from "@/lib/taskDetail/format";

interface StatusLineProps {
  state: StateEvent | null;
  connected: boolean;
  /** How alive the session is (see `resolveAliveness`). Only `ended` is a
   *  statement that nothing more can happen; `idle` is a running CLI waiting at
   *  its prompt, which reads as "Bereit" like any other quiet moment. The old
   *  boolean could not tell those apart and therefore announced a finished
   *  session at one that was merely quiet. */
  aliveness?: ChatAliveness;
  /** A send has gone out and the transcript hasn't shown any sign of the turn
   *  yet. Local knowledge, and honest about being exactly that: it says the
   *  message left, not that the agent received or started it. */
  sending?: boolean;
  /** What the agent is doing RIGHT NOW, from a structured event (the tool
   *  call whose result has not arrived yet). Replaces the rotating verb with
   *  the tool's own title ("Read poll.sh", "$ git diff"). Only honoured while
   *  the probe says working — a stale activity never outranks the state. */
  activity?: { title: string } | null;
  /** The live task of a chat that shows task sections (spec A, S5). With it,
   *  `task_working` says nothing while a task head is on screen (the head
   *  says it, K3) and otherwise names the task as a link; `waiting_model`
   *  names it too. Absent = the chat as before (other harnesses). */
  task?: { taskId: string; title: string; deliveredAt?: string | null } | null;
  /** A head of the live task's section is in the viewport. */
  taskHeadVisible?: boolean;
  /** The chat just opened and no state has arrived yet (round-4 t1 NICE-2).
   *  Says "Loading…" in neutral tones instead of the ocker warning; the
   *  caller ends it after a short grace, so a probe that never answers
   *  still reads as unknown. A real state always wins. */
  loading?: boolean;
  /** The agent has a terminal the operator can open. An ACP agent has none
   *  (`headless_chat`) — its unknown state then does not point at one. */
  hasTerminal?: boolean;
  /** What the chat header used to say under the title (header variant A,
   *  operator 01.12.2026): "for 3 min · 75 tok/s" while a turn runs,
   *  "Switching …" while a restart is open. Shown after the working label,
   *  and on its own at rest — where the line is otherwise empty. A slot
   *  that renders nothing leaves no line behind (`empty:hidden`). */
  meta?: ReactNode;
}

/**
 * The probe ran and could not classify the agent's state. The one predicate
 * the status line ("Status unknown") and the composer's Stop share, so the
 * two never disagree (user test 21.11.2026: "Ready" next to a Stop). Not
 * `!state`: before the first probe tick nothing is unknown yet.
 */
export function isStatusUnknown(state: StateEvent | null): boolean {
  return state?.status === "unknown";
}

/** One line, left edge on the message column (px-4 md:px-5). */
const LINE_CLASS = "flex items-center gap-2 px-4 md:px-5 pb-1.5 text-[12px]";

interface StatusDisplay {
  dotColor: string;
  textColor: string;
  label: string;
  pulse: boolean;
}

/**
 * Wechselnde Verben fuer den Arbeits-Zustand (Operator-Wunsch 18.08.2026, nach
 * dem Vorbild der Claude-Code-CLI). Ein starres "Arbeitet…" ueber Minuten sieht
 * aus wie ein eingefrorenes UI; ein Wort, das sich alle paar Sekunden aendert,
 * zeigt Leben — ohne etwas zu behaupten, das wir nicht wissen. Deshalb sind alle
 * Begriffe bewusst inhaltsleer: sie beschreiben NICHT, was der Agent tut (das
 * wuesste nur er selbst), sondern nur DASS er laeuft. Der pulsierende Punkt
 * bleibt das eigentliche Signal.
 */
/** Die Liste steht im Katalog (`sessions.status.workingWords`, EN/DE), mit `|`
 *  getrennt — next-intl liefert keine Arrays. */
function useWorkingWords(): readonly string[] {
  const t = useTranslations("sessions.status");
  return t("workingWords").split("|");
}

/** Wie lange ein Wort stehen bleibt. Kurz genug, dass es lebendig wirkt, lang
 *  genug, dass man es zu Ende lesen kann, bevor es wechselt. */
export const WORKING_WORD_INTERVAL_MS = 4000;

/** Liefert das aktuelle Arbeits-Verb und rotiert es, solange gearbeitet wird.
 *  Der Startpunkt wird bei jedem NEUEN Arbeitsabschnitt neu gewuerfelt, damit
 *  nicht jeder Zug mit demselben Wort beginnt; steht der Agent still, laeuft
 *  kein Timer (kein Rendern im Ruhezustand). */
function useWorkingWord(active: boolean): string {
  const WORKING_WORDS = useWorkingWords();
  const [tick, setTick] = useState(0);
  const [seed, setSeed] = useState(0);

  // Gewuerfelt wird im Effekt, NICHT im Render (Review 20.08.2026). Vorher
  // standen `seed.current = Math.random()…` und `wasActive.current = active`
  // im Render-Koerper — beides verbietet React, und beides hatte eine echte
  // Folge: der Server-Render wuerfelte ein anderes Verb als der Client beim
  // Hydrieren (Hydration-Mismatch, im Test durch zwei ungleiche
  // renderToStaticMarkup-Ausgaben belegt), und unter Concurrent Rendering
  // liess ein verworfener Render `wasActive.current = true` stehen, womit der
  // naechste Zug NICHT neu wuerfelte — genau das, was die Zufallsauswahl
  // verhindern soll. Der Effekt haengt ohnehin an `active` und laeuft damit
  // exakt einmal pro Arbeitsabschnitt. `tick` faengt dabei wieder bei 0 an,
  // damit das erste Wort eines Zuges sein volles Intervall steht.
  useEffect(() => {
    if (!active) return;
    setSeed(Math.floor(Math.random() * WORKING_WORDS.length));
    setTick(0);
    const id = setInterval(() => setTick((t) => t + 1), WORKING_WORD_INTERVAL_MS);
    return () => clearInterval(id);
  }, [active]);

  return WORKING_WORDS[(seed + tick) % WORKING_WORDS.length];
}

/** How long "waiting for the model" stays neutral (round-5 t1 NICE-2). A
 *  model takes a few seconds for its first turn on every start (live ~6 s):
 *  that is the normal way of a start, not a warning. Ocker only once the
 *  task has waited this long since its delivery (box off, model loading). */
export const WAITING_MODEL_GRACE_MS = 20_000;

/** True once `waiting` has lasted past the grace — counted from `sinceIso`
 *  (the task's delivery) when known, else from when the state came. The
 *  clock is read in the effect, never in the render (cf. useWorkingWord). */
function useWaitedTooLong(waiting: boolean, sinceIso: string | null | undefined): boolean {
  const [late, setLate] = useState(false);
  const sinceMs = parseTs(sinceIso)?.getTime() ?? null;
  useEffect(() => {
    if (!waiting) {
      setLate(false);
      return;
    }
    const left = (sinceMs ?? Date.now()) + WAITING_MODEL_GRACE_MS - Date.now();
    if (left <= 0) {
      setLate(true);
      return;
    }
    setLate(false);
    const id = setTimeout(() => setLate(true), left);
    return () => clearTimeout(id);
  }, [waiting, sinceMs]);
  return late;
}

type Labels = (key: string) => string;

const unknownDisplay = (t: Labels, hasTerminal: boolean): StatusDisplay => ({
  dotColor: C.warning,
  textColor: STATUS_TEXT.warning,
  label: t(hasTerminal ? "unknown" : "unknownNoTerminal"),
  pulse: false,
});

// Before the first state frame: nothing is known yet, and nothing is wrong.
const loadingDisplay = (t: Labels): StatusDisplay => ({
  dotColor: C.textDim,
  textColor: C.textMuted,
  label: t("loading"),
  pulse: false,
});

// A finished session is a normal end state, not a fault: neutral tones, no
// pulse, and it says what happens next instead of leaving the operator to
// wonder whether typing is even possible. Amber stays reserved for the case
// that genuinely needs attention — the session is live but we cannot read it.
const endedDisplay = (t: Labels): StatusDisplay => ({
  dotColor: C.textDim,
  textColor: C.textMuted,
  label: t("ended"),
  pulse: false,
});

// Local, and scoped to exactly what we know: the request left the browser.
// It deliberately does NOT claim the agent got it or started working — that
// only becomes true when a real state/tool/message frame arrives, which is
// what clears this.
const sendingDisplay = (t: Labels): StatusDisplay => ({
  dotColor: STATUS.busy,
  textColor: STATUS_TEXT.info,
  label: t("sent"),
  pulse: true,
});

function resolveDisplay(
  state: StateEvent | null,
  connected: boolean,
  aliveness: ChatAliveness,
  sending: boolean,
  workingWord: string,
  activity: { title: string } | null,
  t: Labels,
  loading = false,
  hasTerminal = true,
  modelLate = true,
): StatusDisplay {
  // Outranks the pane probe on purpose: right after a send the probe still
  // reports the PREVIOUS state (idle), and showing "Bereit" one frame after the
  // operator hit send is exactly the unresponsive feeling this round is about.
  if (sending) {
    return sendingDisplay(t);
  }
  if (aliveness === "ended") {
    return endedDisplay(t);
  }
  if (loading && !state) {
    return loadingDisplay(t);
  }
  // `isStatusUnknown` spelled out: TS narrows the switch below only on the literal.
  if (!connected || !state || state.status === "unknown") {
    return unknownDisplay(t, hasTerminal);
  }

  switch (state.status) {
    case "working":
      // Ein laufendes Werkzeug ist konkreter als jedes Verb: es stammt aus
      // dem Transkript, nicht aus geratenem Bildschirmtext (Befund 10.09.2026).
      if (activity) {
        return { dotColor: STATUS.busy, textColor: STATUS_TEXT.info, label: activity.title, pulse: true };
      }
      return { dotColor: STATUS.busy, textColor: STATUS_TEXT.info, label: `${workingWord}…`, pulse: true };
    case "task_working":
      // A task turn of an ACP agent runs through the bridge, not the chat
      // (follow-up to ADR-097). `activity` is the CHAT's open tool: the
      // task's tools never reach the chat's events (#898), and the chat is
      // not busy here — an open chat tool is a stale one (review Z3/UI-2).
      return { dotColor: STATUS.busy, textColor: STATUS_TEXT.info, label: t("taskWorking"), pulse: true };
    case "waiting_model":
      // A task is delivered, the agent's model has not answered yet (box off,
      // still loading) — honest, and not the agent's fault. Neutral during a
      // normal start; ocker once it lasts (round-5 t1 NICE-2).
      return modelLate
        ? { dotColor: C.warning, textColor: STATUS_TEXT.warning, label: t("waitingForModel"), pulse: false }
        : { dotColor: C.textDim, textColor: C.textMuted, label: t("waitingForModel"), pulse: false };
    case "waiting_input":
      // An open question (ACP card, P3) or a CLI menu waits on the operator,
      // not on the model — say so instead of "Thinking…" (live 13.10.2026).
      return { dotColor: STATUS.busy, textColor: STATUS_TEXT.info, label: t("waitingForAnswer"), pulse: false };
    case "permission_prompt":
      return { dotColor: C.warning, textColor: STATUS_TEXT.warning, label: t("waitingApproval"), pulse: false };
    case "idle":
      return { dotColor: C.textDim, textColor: C.textMuted, label: t("ready"), pulse: false };
  }
}

/**
 * Das Arbeits-Wort buchstabenweise (Livefeed-Look, Operator-Wunsch
 * 04.09.2026): jeder Buchstabe ist ein eigenes <span>, damit ein Lichtlauf
 * durch die Buchstaben ziehen und ein neues Wort buchstabenweise
 * hereinkommen kann (CSS `.status-letter`, globals.css). Die Ellipse bleibt
 * ein ruhiges Zeichen am Ende. Der `key` am Wort sorgt dafuer, dass beim
 * Wechsel neue Buchstaben eingehaengt werden — ihre Eintritts-Animation ist
 * der „Swap". Nur der Arbeits-Zustand wird so gesetzt; jede andere Zeile
 * bleibt schlichter Text.
 */
function LetterWord({ word }: { word: string }) {
  return (
    <span key={word} className="status-word" aria-label={`${word}…`}>
      {Array.from(word).map((ch, i) => (
        <span
          key={i}
          data-letter=""
          aria-hidden="true"
          className="status-letter"
          style={{ animationDelay: `${i * 60}ms, ${i * 40}ms, ${i * 35}ms` }}
        >
          {ch}
        </span>
      ))}
      <span aria-hidden="true">…</span>
    </span>
  );
}

export function StatusLine({
  state,
  connected,
  aliveness = "active",
  sending = false,
  activity = null,
  task = null,
  taskHeadVisible = false,
  loading = false,
  hasTerminal = true,
  meta = null,
}: StatusLineProps) {
  const t = useTranslations("sessions.status");
  const tAll = useTranslations();
  const locale = useLocale();
  // Der Hook muss VOR jedem fruehen Return laufen (Regeln der Hooks); er ist nur
  // aktiv, wenn wirklich gearbeitet wird, und laesst sonst keinen Timer laufen.
  const workingWord = useWorkingWord(connected && state?.status === "working" && !sending);
  const modelLate = useWaitedTooLong(connected && state?.status === "waiting_model", task?.deliveredAt);
  const display = resolveDisplay(state, connected, aliveness, sending, workingWord, activity, t, loading, hasTerminal, modelLate);
  const working = !sending && aliveness !== "ended" && connected && state?.status === "working";
  // Only a running CHAT turn shows its tool title (mono, one line).
  const toolRuns = !sending && aliveness !== "ended" && connected && !!activity
    && state?.status === "working";
  // Buchstaben-Lauf nur fuer das Verb; ein Werkzeug-Titel steht ruhig da
  // (Monospace, eine Zeile, abgeschnitten — nichts springt).
  const showVerb = working && !activity;

  // A task section in the chat (spec A): the task is named, as a link.
  const live = !sending && aliveness !== "ended" && connected;
  const status = state?.status;
  if (task && live && status === "task_working" && taskHeadVisible) return null;
  if (task && live && (status === "task_working" || status === "waiting_model")) {
    const waiting = status === "waiting_model";
    // Ocker only once the model keeps the task waiting (NICE-2).
    const warn = waiting && modelLate;
    const word = waiting
      ? null
      : capitalize(tAll("tasks.detail.line.task.in_progress"), locale);
    const marker = "\u0000";
    const sentence = waiting
      ? t("waitingForModelTask", { title: marker })
      : t("taskInProgress", { word: word ?? "", title: marker });
    const [before, after = ""] = sentence.split(marker);
    return (
      <div
        className={LINE_CLASS}
        style={{ color: warn ? STATUS_TEXT.warning : C.textMuted }}
        // "Task in progress" comes and goes as the task head scrolls across
        // the screen edge — announcing that would talk on every scroll. Only
        // the waiting sentence (a real state change) is announced.
        aria-live={waiting ? "polite" : undefined}
      >
        <span
          data-testid="status-dot"
          data-live="false"
          className="status-dot relative inline-flex h-1.5 w-1.5 shrink-0 rounded-full"
          style={{ backgroundColor: warn ? C.warning : C.textDim, ["--status-dot" as string]: warn ? C.warning : C.textDim }}
        />
        <span data-testid="status-label" className="min-w-0 flex items-center">
          <span className="shrink-0 whitespace-pre">{before}</span>
          <Link
            href={`/tasks?task=${encodeURIComponent(task.taskId)}`}
            className="min-w-0 truncate min-h-11 -my-4 flex items-center underline-offset-2 hover:underline"
            style={{ color: C.textSecondary }}
          >
            {task.title}
          </Link>
          {after && <span className="shrink-0 whitespace-pre">{after}</span>}
        </span>
      </div>
    );
  }

  // At rest the line says nothing (header variant A, operator 01.12.2026:
  // status only while the agent works). "Ready" was a word on every quiet
  // chat; quiet is the default now. Warnings (unknown, permission, ended,
  // waiting for the model) still speak.
  const idleReady = !sending && aliveness !== "ended" && connected && state?.status === "idle";
  if (idleReady) {
    return (
      <div data-testid="status-line-rest" className={`${LINE_CLASS} empty:hidden`} style={{ color: C.textMuted }}>
        {meta}
      </div>
    );
  }

  return (
    // Left edge lines up with the message column (px-4 md:px-5), so the status
    // reads as the last line of the conversation rather than composer chrome.
    <div
      data-testid="status-line"
      className={LINE_CLASS}
      style={{ color: display.textColor }}
      aria-live="polite"
    >
      {/* Leucht-Punkt mit auslaufendem Ring, solange etwas passiert (CSS
          `.status-dot[data-live]`); still und ohne Schein in jedem Ruhe- oder
          Warnzustand. Farbe bleibt die des Zustands. */}
      <span
        data-testid="status-dot"
        data-live={display.pulse}
        className="status-dot relative inline-flex h-1.5 w-1.5 shrink-0 rounded-full"
        style={{ backgroundColor: display.dotColor, ["--status-dot" as string]: display.dotColor }}
      />
      <span
        data-testid="status-label"
        className={toolRuns ? "font-mono truncate" : undefined}
        title={toolRuns ? activity?.title : undefined}
      >
        {showVerb ? <LetterWord word={workingWord} /> : display.label}
      </span>
      {display.pulse && meta && (
        <span
          data-testid="status-meta"
          className="shrink-0 empty:hidden before:mr-2 before:content-['·']"
          style={{ color: C.textMuted }}
        >
          {meta}
        </span>
      )}
    </div>
  );
}
