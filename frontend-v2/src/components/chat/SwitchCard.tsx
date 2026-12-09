"use client";

/**
 * SwitchCard — a chat switch (ADR-105) where it happened in the timeline.
 *
 * One card, five states, read from the switch row of MC's record:
 * - `pending`: asked for, the new session is not answering yet — neutral,
 *   the info colour on the dot only;
 * - `done` after a restart: "A → B" plus the size of the handoff package,
 *   which opens on a tap (the operator sees what the new model was told);
 *   a package that had to drop the oldest messages says "n of m";
 * - `done` with a native resume (omp found the old session again): no
 *   package was used, the card says so instead of a size;
 * - `done` model only: the same session, another model;
 * - `failed`: the red card — "Switch failed — still on A", the reason in the
 *   UI language, and on the newest switch the one button "Switch back"
 *   (F6: the old session is still there and resumes natively).
 *
 * Look (chat elements redesign 01.12.2026): every state but `failed` is a
 * centred hairline divider; `failed` is a quiet line with one red dot and
 * "Switch back" as an underlined action — no card, no frame (K6/K8).
 */
import { useState } from "react";
import { useLocale, useTranslations } from "next-intl";

import type { SwitchRow } from "@/lib/api";
import { C, STATUS_TEXT } from "@/lib/colors";
import { BusySheet, pairLabel, usePairLookups, useRefusalText, useSwitchAction, type PairLookups } from "./PairPicker";
import { TIMELINE_CARD_GUTTER } from "./timelineCard";
import { TimelineDivider } from "./TimelineDivider";

export type SwitchCardKind = "pending" | "done" | "native" | "model" | "failed";

export function switchCardKind(row: Pick<SwitchRow, "status" | "path" | "nativeResume">): SwitchCardKind {
  if (row.status === "pending") return "pending";
  if (row.status === "failed") return "failed";
  if (row.path === "model_only") return "model";
  if (row.nativeResume) return "native";
  return "done";
}

/** "6.2k" / "6,2k" — tokens in the UI language, one decimal from 1000 on. */
export function formatTokens(n: number, locale: string): string {
  if (n < 1000) return String(n);
  return `${new Intl.NumberFormat(locale, { maximumFractionDigits: 1 }).format(n / 1000)}k`;
}

/** Whether the card offers "switch back": a failed restart (or switch
 *  back) that is still the chat's newest switch. A failed model-only switch
 *  left the chat where it was — there is nothing to go back to. */
export function offersSwitchBack(row: Pick<SwitchRow, "status" | "path">, latest: boolean): boolean {
  return latest && row.status === "failed" && (row.path === "restart" || row.path === "switch_back");
}

export function SwitchCardView({
  row,
  latest,
  lookups,
  onSwitchBack,
  backBusy = false,
  backError = null,
}: {
  row: SwitchRow;
  latest: boolean;
  lookups: PairLookups;
  onSwitchBack?: () => void;
  backBusy?: boolean;
  backError?: string | null;
}) {
  const t = useTranslations("cockpit.switch");
  const locale = useLocale();
  const [open, setOpen] = useState(false);
  const kind = switchCardKind(row);
  const from = pairLabel(row.from, lookups) || t("unknownPair");
  const to = pairLabel(row.to, lookups) || t("unknownPair");
  const failed = kind === "failed";
  const code = row.error?.code ?? "generic";
  const reasonKey = `error.${code}`;
  const reason = t.has(reasonKey) ? t(reasonKey) : t("error.generic");
  const tokens = row.realTokens ?? row.estTokens ?? 0;
  const hasPackage = kind === "done" && !!row.package;
  const truncated = !!row.truncated && (row.messagesTotal ?? 0) > 0;

  const title =
    kind === "pending"
      ? t("pendingTitle")
      : kind === "failed"
        ? t("failedTitle", { pair: from })
        : row.path === "switch_back"
          ? t("backTitle")
          : kind === "model"
            ? t("modelTitle")
            : t("doneTitle");

  const details = (
    <>
      {kind === "native" && (
        <span data-testid="switch-card-native">{t("nativeResume")}</span>
      )}

      {hasPackage && (
        <button
          type="button"
          data-testid="switch-card-package-toggle"
          aria-expanded={open}
          onClick={() => setOpen((o) => !o)}
          className="inline-flex min-h-11 md:min-h-0 items-center gap-1 text-xs cursor-pointer"
          style={{ color: C.textMuted }}
        >
          <span className="tabular-nums">{t("handoff", { tokens: formatTokens(tokens, locale) })}</span>
          <span aria-hidden="true">·</span>
          <span className="underline underline-offset-2">{open ? t("hide") : t("show")}</span>
        </button>
      )}

      {hasPackage && truncated && (
        <p data-testid="switch-card-truncated" className="m-0 text-xs" style={{ color: C.textMuted }}>
          {t("truncated", { included: row.messagesIncluded ?? 0, total: row.messagesTotal ?? 0 })}
        </p>
      )}
    </>
  );

  const packageText = hasPackage && open && (
    <pre
      data-testid="switch-card-package"
      className="mt-1 max-h-80 overflow-auto whitespace-pre-wrap break-words rounded-md px-3 py-2 text-left text-xs leading-normal"
      style={{ background: C.bgElevated, color: C.textSecondary }}
    >
      {row.package}
    </pre>
  );

  // Chat elements redesign (01.12.2026): a switch that worked (or is under
  // way) is a centred hairline divider — "Switched: A → B", the handoff
  // below it. No card, no frame.
  if (!failed) {
    return (
      <TimelineDivider
        testId="switch-card"
        role="status"
        data={{ "data-kind": kind }}
        dot={kind === "pending" ? C.info : undefined}
        label={
          <>
            <span data-testid="switch-card-title" style={{ color: C.textSecondary }}>{title}</span>
            <span aria-hidden="true">: </span>
            <span data-testid="switch-card-pair">{t("pair", { from, to })}</span>
          </>
        }
        sub={
          kind === "native" || hasPackage ? (
            <>
              {details}
              {packageText}
            </>
          ) : undefined
        }
      />
    );
  }

  // A failed switch is a real error, still without a box: one small red dot,
  // the sentence in secondary text, "Switch back" as a quiet underlined
  // action (the same shape as ChatErrorCard).
  return (
    <div className={TIMELINE_CARD_GUTTER}>
      <div data-testid="switch-card" data-kind={kind} role="alert" className="py-1">
        <p className="m-0 flex flex-wrap items-baseline gap-x-2 text-sm leading-normal">
          <span
            data-testid="switch-card-dot"
            aria-hidden="true"
            className="inline-block size-1.75 shrink-0 self-center rounded-full"
            style={{ background: C.error }}
          />
          <span data-testid="switch-card-title" style={{ color: C.textSecondary }}>
            {title}
          </span>
          {offersSwitchBack(row, latest) && onSwitchBack && (
            <button
              type="button"
              data-testid="switch-card-back"
              onClick={onSwitchBack}
              disabled={backBusy}
              className="inline-flex min-h-11 md:min-h-0 items-center text-sm underline underline-offset-2 cursor-pointer disabled:cursor-default"
              style={{ color: C.textMuted }}
            >
              {t("switchBack", { pair: from })}
            </button>
          )}
        </p>
        <p data-testid="switch-card-reason" className="m-0 pl-4 break-words text-xs leading-normal" style={{ color: C.textMuted }}>
          {t("failedBody", { pair: to, reason })}
        </p>
        {backError && (
          <p data-testid="switch-card-back-error" role="alert" className="m-0 mt-1 pl-4 text-xs" style={{ color: STATUS_TEXT.error }}>
            {backError}
          </p>
        )}
      </div>
    </div>
  );
}

/** The card in the timeline: labels from the runtime queries, "switch back"
 *  through the same action (and busy sheet) as the picker. */
export function SwitchCard({ info }: { info: { row: SwitchRow; chatId: string; latest: boolean } }) {
  const lookups = usePairLookups();
  const refusalText = useRefusalText();
  const action = useSwitchAction(info.chatId);
  return (
    <>
      <SwitchCardView
        row={info.row}
        latest={info.latest}
        lookups={lookups}
        onSwitchBack={() => action.send({ kind: "back" })}
        backBusy={action.state.phase === "sending"}
        backError={action.state.phase === "refused" ? refusalText(action.state.code) : null}
      />
      <BusySheet
        options={action.state.phase === "busy" ? action.state.options : null}
        onChoose={action.choose}
        onCancel={action.cancel}
      />
    </>
  );
}
