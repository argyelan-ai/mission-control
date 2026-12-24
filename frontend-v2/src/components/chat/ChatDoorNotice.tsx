"use client";
/**
 * A sentence in place of a chat, with the way to the chat list and, where it
 * helps, "Try again". Used by the doors to the chats (`/chat` and the
 * sessions page) so that nothing ever opens blank or as another chat.
 */
import Link from "next/link";
import { useTranslations } from "next-intl";
import { C } from "@/lib/colors";
import { ALL_CHATS_HREF } from "@/lib/chatLinks";

/** A sentence instead of a chat, with the way to the list. */
export function ChatDoorNotice({ text, onAgain, testId }: { text: string; onAgain?: () => void; testId: string }) {
  const t = useTranslations("chatView");
  return (
    <div data-testid={testId} role="status" className="flex flex-1 flex-col items-center justify-center gap-4 p-6 text-center">
      <p className="max-w-sm text-sm" style={{ color: C.textSecondary }}>
        {text}
      </p>
      <div className="flex items-center gap-2">
        {onAgain && (
          <button
            type="button"
            onClick={onAgain}
            className="min-h-touch rounded-md px-3 text-sm cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
            style={{ color: C.textPrimary, border: `1px solid ${C.border}` }}
          >
            {t("tryAgain")}
          </button>
        )}
        <Link
          href={ALL_CHATS_HREF}
          className="inline-flex items-center min-h-touch rounded-md px-3 text-sm transition-colors hover:bg-[var(--color-bg-hover)]"
          style={{ color: C.textSecondary }}
        >
          {t("toList")}
        </Link>
      </div>
    </div>
  );
}

