"use client";

import { useEffect, useRef, useState } from "react";
import { Check, Copy } from "lucide-react";
import { useTranslations } from "next-intl";
import { C } from "@/lib/colors";
import { copyText } from "@/lib/clipboard";

/** How long "Copied" stays before the button is a plain copy icon again. */
export const COPIED_MS = 1600;

/**
 * "Copy" under an assistant message: the message's own markdown goes onto
 * the clipboard, exactly as the agent wrote it. Always visible — a phone has
 * no hover. After the tap the icon turns into a check and a short "Copied"
 * (or "Copy not available" where the browser refuses) appears to its right;
 * the button is the last one in the row, so the word growing never moves
 * another button.
 */
export function CopyMessageButton({ text }: { text: string }) {
  const t = useTranslations("chat");
  const [state, setState] = useState<"ok" | "failed" | null>(null);
  const timer = useRef<number | null>(null);
  useEffect(
    () => () => {
      if (timer.current) window.clearTimeout(timer.current);
    },
    [],
  );

  async function onCopy() {
    const ok = await copyText(text);
    setState(ok ? "ok" : "failed");
    if (timer.current) window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setState(null), COPIED_MS);
  }

  return (
    <button
      type="button"
      data-testid="copy-message"
      aria-label={t("copyMessage")}
      title={t("copyMessage")}
      onClick={() => void onCopy()}
      className="inline-flex items-center gap-1.5 min-h-11 min-w-11 rounded bg-transparent border-0 p-0 cursor-pointer"
    >
      <span className={`inline-flex ${state === "ok" ? "" : "opacity-70"}`} style={{ color: C.textSecondary }}>
        {state === "ok" ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
      </span>
      <span
        data-testid="copy-message-status"
        aria-live="polite"
        className={state ? "pr-1 text-xs" : "sr-only"}
        style={{ color: C.textMuted }}
      >
        {state === "ok" ? t("copied") : state === "failed" ? t("copyFailed") : ""}
      </span>
    </button>
  );
}
