"use client";

/**
 * ChatOptionsSheet — everything the desktop header keeps in its toolbar,
 * folded into one bottom sheet for the mobile chat screen.
 *
 * Why a sheet and not a toolbar: on a phone the chat screen has room for the
 * conversation and nothing else. The desktop's two segmented switchers plus
 * the panel rail would eat a third of the viewport, so they move behind the
 * one affordance a phone user expects for "the rest of this screen's
 * options" — and they arrive in the thumb zone, not under the notch.
 *
 * Owns no state of its own: the caller holds view/detail/panel state (it is
 * persisted per-agent in localStorage by sessions/page.tsx) and this only
 * reports intent.
 *
 * The View section (Chat/Terminal) is withheld for a `headless_chat` agent,
 * the same condition that already hides it from the desktop header (see
 * ChatView.tsx + docs/specs/chat-over-acp.md, Goal: "The Chat/Terminal toggle
 * is not rendered for such agents"). The mobile sheet used to skip that
 * check: the toggle rendered and the "Terminal" radio even showed a
 * checkmark, but for a headless agent `effectiveView` ignores the stored
 * choice and stays on "chat" — a visible control that could never do
 * anything (operator report, 09.10.2026).
 */
import { AnimatePresence, motion } from "framer-motion";
import { useTranslations } from "next-intl";
import { Check, MonitorPlay, MessagesSquare, Users, X } from "lucide-react";
import { C, alpha } from "@/lib/colors";
import { CENTER_VIEWS, DETAIL_LEVELS, type CenterView, type DetailLevel } from "./chatOptions";
import { panelsFor, type ChatPanelAgent, type ChatPanelChatKind, type PanelId } from "@/extensionPoints/chatPanels";
import { useLabel } from "@/extensionPoints/useLabel";

const VIEW_ICON: Record<CenterView, typeof MonitorPlay> = {
  chat: MessagesSquare,
  terminal: MonitorPlay,
};

interface ChatOptionsSheetProps {
  open: boolean;
  onClose: () => void;
  /** The view actually in effect (already narrowed by `canChat`). */
  centerView: CenterView;
  onCenterViewChange: (view: CenterView) => void;
  /** False for agents with no transcript — the Chat row is then unreachable. */
  canChat: boolean;
  /** True for an ACP-driven agent (docs/specs/chat-over-acp.md) — its second
   *  console runs no job, so the View section (Chat/Terminal) is withheld
   *  entirely rather than offered and ignored. */
  headlessChat: boolean;
  detailLevel: DetailLevel;
  onDetailLevelChange: (level: DetailLevel) => void;
  /** Omitted when the caller has no side panels to offer. */
  onOpenPanel?: (panel: PanelId) => void;
  /** Which chat the sheet belongs to; its Panels rows are the `chat.panel`
   *  entries with `trigger: "header"` for this kind — the same list the
   *  desktop header buttons read (ADR-107). */
  chatKind?: ChatPanelChatKind;
  /** The agent of the chat: panels that apply only to some agents (the seal
   *  of a sealed place) are offered by what it can do, never by its name. */
  agent?: ChatPanelAgent | null;
  /** Who can be talked to across harnesses (ADR-100 §4) — moved here from the
   *  header line (variant C, 2026-11-18). Omitted = no directory loaded. */
  reachable?: number | null;
  onOpenDirectory?: () => void;
}

function SectionLabel({ children }: { children: React.ReactNode }) {
  return (
    <div className="label-sys px-1 pb-2 pt-4" style={{ color: C.textMuted }}>
      {children}
    </div>
  );
}

export function ChatOptionsSheet({
  open,
  onClose,
  centerView,
  onCenterViewChange,
  canChat,
  headlessChat,
  detailLevel,
  onDetailLevelChange,
  onOpenPanel,
  chatKind = "agent",
  agent = null,
  reachable = null,
  onOpenDirectory,
}: ChatOptionsSheetProps) {
  const t = useTranslations("sessions");
  const tComms = useTranslations("comms");
  const labelOf = useLabel();
  const panels = onOpenPanel ? panelsFor(chatKind, "header", agent) : [];
  return (
    <AnimatePresence>
      {open && (
        <>
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.18 }}
            // Top edge at the app bar, not at 0: this lives inside the content
            // column's z-10 stacking context and can never paint over the
            // z-40 header (see --mobile-chat-topbar-h). Stopping there is honest;
            // pretending to cover it would just leave a bright strip.
            className="fixed inset-x-0 bottom-0 top-[var(--mobile-chat-topbar-h)] z-40 md:hidden"
            // Scrim derived from the palette's deepest neutral (bg-deep at
            // 75%), not the warm near-black the older MobileNav drawer uses —
            // v4 off-blacks are neutral by doctrine.
            style={{ background: alpha(C.scrim, 0.75) }}
            onClick={onClose}
            aria-hidden="true"
          />
          <motion.div
            role="dialog"
            aria-modal="true"
            aria-label={t("chatOptions")}
            data-testid="chat-options-sheet"
            initial={{ y: "100%" }}
            animate={{ y: 0 }}
            exit={{ y: "100%" }}
            transition={{ duration: 0.28, ease: [0.16, 1, 0.3, 1] }}
            className="fixed inset-x-0 bottom-0 z-50 md:hidden px-3 pb-safe"
            style={{
              background: C.bgElevated,
              borderTopLeftRadius: "var(--radius-xl)",
              borderTopRightRadius: "var(--radius-xl)",
              // The 2px accent edge is this system's "this is an overlay" mark.
              borderTop: `2px solid ${C.accent}`,
              boxShadow: "var(--shadow-elevated)",
            }}
          >
            <div className="flex items-center justify-between pt-3 pb-1">
              <span className="text-[16px] font-semibold" style={{ color: C.textPrimary }}>
                {t("options")}
              </span>
              <button
                type="button"
                onClick={onClose}
                aria-label={t("closeOptions")}
                className="flex items-center justify-center w-10 h-10 rounded-lg cursor-pointer"
                style={{ color: C.textMuted }}
              >
                <X size={17} />
              </button>
            </div>

            {!headlessChat && (
              <>
                <SectionLabel>{t("sectionView")}</SectionLabel>
                <div role="radiogroup" aria-label={t("sectionView")} className="flex flex-col">
                  {CENTER_VIEWS.map(({ key, labelKey }) => {
                    const Icon = VIEW_ICON[key];
                    const active = centerView === key;
                    const disabled = key === "chat" && !canChat;
                    return (
                      <button
                        key={key}
                        type="button"
                        role="radio"
                        aria-checked={active}
                        disabled={disabled}
                        title={disabled ? t("noTranscript") : undefined}
                        onClick={() => {
                          onCenterViewChange(key);
                          onClose();
                        }}
                        className="flex items-center gap-3 min-h-touch px-2 rounded-lg text-left cursor-pointer disabled:cursor-not-allowed disabled:opacity-40"
                        style={{ color: active ? C.textPrimary : C.textSecondary }}
                      >
                        <Icon size={16} style={{ color: active ? C.accent : C.textMuted }} aria-hidden="true" />
                        <span className="flex-1 text-[14px]">{t(labelKey)}</span>
                        {active && <Check size={15} style={{ color: C.accent }} aria-hidden="true" />}
                      </button>
                    );
                  })}
                </div>
              </>
            )}

            {onOpenPanel && panels.length > 0 && (
              <>
                <SectionLabel>{t("sectionPanels")}</SectionLabel>
                <div className="flex flex-col">
                  {panels.map(({ id: key, label, icon: Icon, sheetDetail }) => (
                    <button
                      key={key}
                      type="button"
                      data-testid={`sheet-panel-${key}`}
                      onClick={() => {
                        onOpenPanel(key);
                        onClose();
                      }}
                      className="flex items-center gap-3 min-h-touch px-2 rounded-lg text-left cursor-pointer"
                      style={{ color: C.textSecondary }}
                    >
                      <Icon size={16} style={{ color: C.textMuted }} aria-hidden="true" />
                      <span className="flex-1 min-w-0 py-2">
                        <span className="block text-[14px]">{labelOf(label)}</span>
                        {sheetDetail && agent ? sheetDetail(agent) : null}
                      </span>
                    </button>
                  ))}
                </div>
              </>
            )}

            {reachable != null && onOpenDirectory && (
              <button
                type="button"
                data-testid="sheet-reachable"
                onClick={() => {
                  onClose();
                  onOpenDirectory();
                }}
                className="flex items-center gap-3 min-h-touch px-2 mt-2 rounded-lg text-left cursor-pointer w-full"
                style={{ color: C.textSecondary }}
              >
                <Users size={16} style={{ color: C.textMuted }} aria-hidden="true" />
                <span className="flex-1 text-sm tabular-nums">{tComms("reachable", { count: reachable })}</span>
              </button>
            )}

            {centerView === "chat" && (
              <>
                <SectionLabel>{t("detailLevel")}</SectionLabel>
                <div
                  role="radiogroup"
                  aria-label={t("detailLevel")}
                  className="flex items-center rounded-lg overflow-hidden mb-3"
                  style={{ border: `1px solid ${C.border}` }}
                >
                  {DETAIL_LEVELS.map(({ key, labelKey }, i) => (
                    <button
                      key={key}
                      type="button"
                      role="radio"
                      aria-checked={detailLevel === key}
                      onClick={() => onDetailLevelChange(key)}
                      className="flex-1 min-h-touch text-[13px] font-medium cursor-pointer transition-colors"
                  data-testid={`sheet-detail-${key}`}
                      style={{
                        background: detailLevel === key ? C.accentSubtle : "transparent",
                        color: detailLevel === key ? C.accent : C.textSecondary,
                        borderLeft: i > 0 ? `1px solid ${C.border}` : undefined,
                      }}
                    >
                      {t(labelKey)}
                    </button>
                  ))}
                </div>
              </>
            )}
          </motion.div>
        </>
      )}
    </AnimatePresence>
  );
}
