"use client";

import { useEffect, useId, useState } from "react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { Switch } from "@/components/foundation/Choice";
import { computerRefusal, setGithubAccess, turnOffComputer } from "@/lib/chatCore/computer";
import type { ChatPlace } from "@/lib/chatCore/types";
import { reasonText } from "./format";

/**
 * The Computer page of a chat with a computer of its own (ADR-121): its state
 * word with one sentence, the GitHub switch (asks first when the computer may
 * hold installed programs) and "Turn off now". Every refusal says why.
 */
export function ComputerPage({ chatId, place, isAdmin }: { chatId: string; place: ChatPlace; isAdmin: boolean }) {
  const t = useTranslations("conversation");
  const tc = useTranslations("conversation.computer");
  const common = useTranslations("common");
  const hintId = useId();
  // Only what the chat's state document says, never what a click should have led to.
  const { state, github } = place;
  const [pending, setPending] = useState<boolean | null>(null);
  const [busy, setBusy] = useState<"off" | "github" | null>(null);
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => setProblem(null), [chatId]);

  const applyGithub = async (next: boolean) => {
    if (busy) return;
    setProblem(null);
    setPending(null);
    setBusy("github");
    try {
      await setGithubAccess(chatId, next);
    } catch (error) {
      setProblem(computerRefusal(error));
    } finally {
      setBusy(null);
    }
  };

  const askGithub = (next: boolean) => {
    if (busy) return;
    setProblem(null);
    if (state === "new") void applyGithub(next);
    else setPending(next);
  };

  const turnOff = async () => {
    if (busy) return;
    setProblem(null);
    setBusy("off");
    try {
      await turnOffComputer(chatId);
    } catch (error) {
      setProblem(computerRefusal(error));
    } finally {
      setBusy(null);
    }
  };

  const offersSwitch = isAdmin && state !== "disabled" && state !== "gone";
  const canTurnOff = isAdmin && (state === "on" || state === "paused");

  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center gap-3 px-3">
        <div className="min-w-0 flex-1">
          <p className="text-sm text-ui-foreground">{tc(`states.${state}`)}</p>
          <p className="text-xs text-ui-muted-foreground">{place.installing ? t("place.installing") : tc(`notes.${state}`)}</p>
        </div>
        {state === "on" ? <span data-testid="computer-on-dot" aria-hidden className="size-2 shrink-0 rounded-full bg-ui-ok" /> : null}
      </div>

      {problem ? (
        <p role="alert" className="px-3 text-sm text-ui-destructive">
          {reasonText(t, problem)}
        </p>
      ) : null}

      {offersSwitch ? (
        <>
          <div className="hairline-b" aria-hidden />
          <div className="flex flex-col gap-2 px-3">
            <div className="flex items-center justify-between gap-3">
              <div className="min-w-0 flex-1">
                <p className="text-sm text-ui-foreground">{tc("github")}</p>
                <p id={hintId} className="text-xs text-ui-muted-foreground">
                  {tc("githubOnlyChat")}
                </p>
              </div>
              <Switch
                checked={github}
                onCheckedChange={askGithub}
                label={tc("github")}
                describedBy={hintId}
                disabled={busy !== null || pending !== null}
              />
            </div>
            {pending !== null ? (
              <div className="flex flex-col gap-2">
                <p className="text-sm text-ui-foreground">{tc("githubRemoves")}</p>
                <div className="flex justify-end gap-2">
                  <Button type="button" variant="ghost" onClick={() => setPending(null)}>
                    {common("cancel")}
                  </Button>
                  <Button type="button" variant="primary" onClick={() => void applyGithub(pending)}>
                    {tc("githubChange")}
                  </Button>
                </div>
              </div>
            ) : null}
          </div>
        </>
      ) : null}

      {canTurnOff ? (
        <>
          <div className="hairline-b" aria-hidden />
          <button
            type="button"
            disabled={busy !== null}
            data-testid="computer-turn-off"
            onClick={() => void turnOff()}
            className="-my-1 flex min-h-12 w-full flex-col justify-center rounded-lg px-3 py-1 text-left outline-none transition-colors hover:bg-ui-muted focus-visible:bg-ui-muted disabled:opacity-50"
          >
            <span className="text-sm text-ui-foreground">{busy === "off" ? tc("turningOff") : tc("turnOff")}</span>
            <span className="text-xs text-ui-muted-foreground">{tc("turnOffStay")}</span>
          </button>
        </>
      ) : null}
    </div>
  );
}
