"use client";

/**
 * The side panels next to the chat and the two header buttons that open them.
 *
 * Until ADR-099 (chat workspace, operator decision 01.11.2026) the buttons
 * stood in their own 58 px strip right of the chat (`PanelRail`). They now sit
 * in the desktop chat header, where the eye already is; the strip is gone.
 *
 * Clicking the active button closes the panel again (the chat goes full
 * width) — no separate collapse control.
 *
 * The panels themselves are entries of the `chat.panel` extension point
 * (`@/extensionPoints/chatPanels`, ADR-107); this file keeps no list.
 *
 * Desktop only (`hidden md:flex`). On the phone the same panels are reached
 * from the header's ⋯ sheet (ChatOptionsSheet) and open full-screen: DESIGN.md
 * K4 allows one action next to ⋯ in a phone title row, and that is the mic.
 */
import { useTranslations } from "next-intl";
import { C } from "@/lib/colors";
import { panelsFor, type ChatPanelAgent, type ChatPanelChatKind, type PanelId } from "@/extensionPoints/chatPanels";
import { useLabel } from "@/extensionPoints/useLabel";

interface HeaderPanelButtonsProps {
  active: PanelId | null;
  onToggle: (panel: PanelId | null) => void;
  /** Which chat the header belongs to; the buttons are the `chat.panel`
   *  entries with `trigger: "header"` for this kind (ADR-107). */
  chatKind?: ChatPanelChatKind;
  /** The agent of the chat; panels with `appliesTo` follow what it can do. */
  agent?: ChatPanelAgent | null;
}

export function HeaderPanelButtons({ active, onToggle, chatKind = "agent", agent = null }: HeaderPanelButtonsProps) {
  const t = useTranslations("sessions");
  const labelOf = useLabel();
  const panels = panelsFor(chatKind, "header", agent);
  if (panels.length === 0) return null;
  return (
    <div
      role="group"
      aria-label={t("sectionPanels")}
      data-testid="header-panel-buttons"
      className="hidden md:flex items-center gap-1 shrink-0"
    >
      {panels.map(({ id: key, label: entryLabel, icon: Icon }) => {
        const isActive = active === key;
        const label = labelOf(entryLabel);
        return (
          <button
            key={key}
            type="button"
            onClick={() => onToggle(isActive ? null : key)}
            aria-pressed={isActive}
            aria-label={label}
            title={label}
            data-testid={`header-panel-${key}`}
            className="flex items-center justify-center size-7.5 rounded-md transition-colors cursor-pointer hover:bg-[var(--color-bg-hover)]"
            // Header variant A (operator 01.12.2026): quiet icons, no frame.
            // Open = the hover surface + primary text (no accent, no frame).
            // The resting state gets no inline background, so the hover class
            // can still show.
            style={{
              color: isActive ? C.textPrimary : C.textMuted,
              ...(isActive ? { background: C.bgHover } : null),
            }}
          >
            <Icon size={17} />
          </button>
        );
      })}
    </div>
  );
}
