"use client";

/**
 * Settings › Chat view — the one switch "New chat view (preview)"
 * (hooks/useChatViewPreview.ts). Admins only (the section is `adminOnly`).
 * Off by default; off changes nothing, and a chat already begun in the new
 * view stays reachable from the chat list either way.
 */
import { useTranslations } from "next-intl";
import { C } from "@/lib/colors";
import { NightSwitch } from "@/components/night/NightSwitch";
import { useChatViewPreview } from "@/hooks/useChatViewPreview";
import type { SectionBodyProps } from "./sectionBodies";

export function ChatViewSection(_props: SectionBodyProps) {
  const t = useTranslations("chatView");
  const preview = useChatViewPreview();
  return (
    <div>
      <div className="mb-6">
        <h2 className="text-base font-semibold" style={{ color: C.textPrimary }}>
          {t("sectionTitle")}
        </h2>
        <p className="text-sm mt-1" style={{ color: C.textMuted }}>
          {t("sectionDescription")}
        </p>
      </div>
      <ul
        className="px-4 py-2"
        style={{ background: C.bgSurface, border: `1px solid ${C.border}`, borderRadius: 12 }}
      >
        <li className="flex items-center gap-3 min-h-12 py-2">
          <span className="flex-1 min-w-0">
            <span className="block text-base" style={{ color: C.textPrimary }}>
              {t("previewLabel")}
            </span>
            <span id="chat-view-preview-hint" className="block text-sm" style={{ color: C.textMuted }}>
              {t("previewHint")}
            </span>
          </span>
          <NightSwitch
            checked={preview.on}
            onChange={preview.save}
            label={t("previewLabel")}
            describedBy="chat-view-preview-hint"
            disabled={!preview.known || preview.saving}
            testId="chat-view-preview"
          />
        </li>
        {preview.failed && (
          <li data-testid="chat-view-preview-failed" role="alert" className="flex items-center gap-3 min-h-12 py-2">
            <span className="flex-1 min-w-0 text-sm" style={{ color: C.textSecondary }}>
              {t("readFailed")}
            </span>
            <button
              type="button"
              onClick={preview.retry}
              className="min-h-touch rounded-md px-3 text-sm cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
              style={{ color: C.textPrimary, border: `1px solid ${C.border}` }}
            >
              {t("tryAgain")}
            </button>
          </li>
        )}
      </ul>
    </div>
  );
}
