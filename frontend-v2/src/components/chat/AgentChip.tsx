"use client";

/**
 * AgentChip — who a new chat goes to (concept "Neuer Chat", P4).
 *
 * "New chat" opens an empty draft at once; this quiet chip above the
 * composer says who answers: "With Alpha ▾". Its menu (a bottom sheet on the
 * phone, a popover on the desktop) has two sections:
 *
 *   New chat       alive agents that can hold a further chat — a tap makes
 *                  that agent the draft's agent; the chat starts on send.
 *   Only one chat  alive agents with just their own chat, dimmed — a tap
 *                  opens that chat ("opens your chat with Lead").
 *
 * and "New group" at the bottom. Each row shows the agent's harness mark
 * (the shared HarnessIcon), the name and, below it, the bound model — the
 * same chain the composer's speed line names (agent model, else the bound
 * runtime's model id, cut by `shortModelName`). No model known → no line. Dead and archived agents, head runs and the
 * group archive are not here (they live in the chat list and settings).
 *
 * While new chats are off (record flag off, or the viewer is no admin) the
 * chip says so before anything is typed: "New chats are off — your chat with
 * Alpha opens."
 */
import { useContext, useEffect, useRef, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { Check, ChevronDown, Users, X } from "lucide-react";
import { C } from "@/lib/colors";
import { ResponsiveModal } from "@/components/shared/ResponsiveModal";
import { PopoverPortal, anchoredBoxStyle, useAnchoredPosition } from "@/lib/anchoredPopover";
import { usePhoneViewport } from "@/lib/chatHistory";
import type { NewChatAgent, NewChatChoices } from "@/lib/chatList";
import { HarnessIcon, harnessLabel } from "@/components/shared/HarnessIcon";
import { useRuntimeRows } from "@/lib/runtimeRows";
import type { Runtime } from "@/lib/types";
import { shortModelName } from "./chatBox";

/** A chip row: the session row's facts plus the harness and model binding
 *  (all carried by the sessions list's `SessionAgent`). */
export type ChipAgent = NewChatAgent & {
  harness?: string | null;
  model?: string | null;
  runtime_id?: string | null;
};

/**
 * The model a row names: the agent's own model first, the bound runtime's
 * model id second — the chat model chain (chatBox: `model ??
 * runtime.model_identifier`), cut the same way (`shortModelName`). Nothing
 * known → null, so the row draws no second line.
 */
export function agentModelLabel(
  agent: Pick<ChipAgent, "model">,
  runtime: Pick<Runtime, "model_identifier"> | null | undefined,
): string | null {
  const own = agent.model && agent.model.trim() ? agent.model : null;
  return shortModelName(own ?? runtime?.model_identifier ?? null);
}

/** The harness mark in a fixed box, so names line up; none without a harness. */
function ChipHarness({ harness, size = 14 }: { harness?: string | null; size?: number }) {
  if (!harness) return null;
  const label = harnessLabel(harness);
  return (
    <span
      data-testid="agent-chip-harness"
      data-harness={harness}
      role="img"
      aria-label={label}
      title={label}
      className="inline-flex items-center justify-center shrink-0"
      style={{ width: size + 2, height: size + 2, color: C.textMuted }}
    >
      <HarnessIcon harness={harness} size={size} />
    </span>
  );
}

type RowText = {
  agent: ChipAgent;
  dimmed: boolean;
  /** After the model on the second line (" · opens your chat"). */
  after?: string;
  /** The second line when no model is known. */
  withoutModel?: string;
};

/** One row of either section: the mark on the left, name over model. Asks
 *  the runtime rows for the bound model only inside a query client (a chip
 *  rendered on its own, e.g. in a unit test, has none: agent model only). */
function AgentRowBody(props: RowText) {
  if (!useContext(QueryClientContext)) return <AgentRowView {...props} model={agentModelLabel(props.agent, null)} />;
  return <AgentRowLoaded {...props} />;
}

function AgentRowLoaded(props: RowText) {
  const { agent } = props;
  const needsRuntime = !(agent.model && agent.model.trim()) && !!agent.runtime_id;
  const { data } = useRuntimeRows(needsRuntime);
  const runtime = needsRuntime ? data?.runtimes.find((r) => r.id === agent.runtime_id) ?? null : null;
  return <AgentRowView {...props} model={agentModelLabel(agent, runtime)} />;
}

function AgentRowView({ agent, dimmed, after, withoutModel, model }: RowText & { model: string | null }) {
  const second = model || withoutModel;
  return (
    <span className="flex items-center gap-3 flex-1 min-w-0">
      <ChipHarness harness={agent.harness} size={15} />
      <span className="flex flex-col min-w-0 flex-1">
        <span data-testid="agent-chip-name" className="text-sm truncate" style={{ color: dimmed ? C.textSecondary : C.textPrimary }}>
          {agent.name}
        </span>
        {second && (
          <span className="text-xs truncate" style={{ color: C.textMuted }}>
            {model ? (
              <>
                <span data-testid="agent-chip-model">{model}</span>
                {after && ` · ${after}`}
              </>
            ) : (
              withoutModel
            )}
          </span>
        )}
      </span>
    </span>
  );
}

export interface AgentChipProps {
  /** The draft's agent; null while nobody alive can be offered. */
  agent: ChipAgent | null;
  choices: NewChatChoices<ChipAgent>;
  /** New chats can be made (record on and the viewer is an admin). */
  newChatsOn: boolean;
  /** The record has answered whether new chats are on. Until then the chip
   *  names the agent only — no claim it might take back a moment later. */
  known?: boolean;
  /** A "New chat" row: this agent answers the draft. */
  onPick: (agentId: string) => void;
  /** An "Only one chat" row: open that agent's own chat. */
  onOpenOwnChat: (agentId: string) => void;
  onNewGroup: () => void;
}

/** The chip's sentence: who answers, or honestly why it is the old chat. */
export function agentChipLabel(
  t: (key: string, values?: Record<string, string>) => string,
  agent: NewChatAgent | null,
  choices: NewChatChoices,
  newChatsOn: boolean,
  known = true,
): string {
  if (!agent) return t("agentChipNone");
  if (!known) return agent.name;
  if (!newChatsOn) return t("newChatOff", { name: agent.name });
  if (choices.canStart.some((a) => a.id === agent.id)) return t("agentChipWith", { name: agent.name });
  return t("agentChipOwnChat", { name: agent.name });
}

export function AgentChip({ agent, choices, newChatsOn, known = true, onPick, onOpenOwnChat, onNewGroup }: AgentChipProps) {
  const t = useTranslations("cockpit");
  const phone = usePhoneViewport();
  const [open, setOpen] = useState(false);
  const chipRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const popoverOpen = open && !phone;
  const menuStyle = useAnchoredPosition(popoverOpen, chipRef, menuRef, { side: "top", align: "start", offset: 4 });

  // Desktop popover: a click elsewhere or Esc closes it (the sheet has its own).
  useEffect(() => {
    if (!popoverOpen) return;
    function onPointerDown(e: PointerEvent) {
      const target = e.target as Node;
      if (!chipRef.current?.contains(target) && !menuRef.current?.contains(target)) setOpen(false);
    }
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") setOpen(false);
    }
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [popoverOpen]);

  const label = agentChipLabel(t, agent, choices, newChatsOn, known);
  const close = () => setOpen(false);

  const menu = (
    <div data-testid="agent-chip-menu" className="flex flex-col p-2">
      {choices.canStart.length > 0 && (
        <section aria-label={t("agentChipSectionNew")} data-testid="agent-chip-section-new">
          <h3 className="label-sys px-2 pt-2 pb-1" style={{ color: C.textMuted }}>
            {t("agentChipSectionNew")}
          </h3>
          {choices.canStart.map((a) => {
            const current = a.id === agent?.id;
            return (
              <button
                key={a.id}
                type="button"
                role="menuitemradio"
                aria-checked={current}
                data-testid="agent-chip-row"
                data-agent={a.id}
                onClick={() => {
                  close();
                  onPick(a.id);
                }}
                className="w-full flex items-center gap-2 px-2 py-1 min-h-touch rounded-md text-sm text-left cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
                style={{ color: C.textPrimary }}
              >
                <AgentRowBody agent={a} dimmed={false} />
                {current && <Check size={15} aria-hidden="true" style={{ color: C.accent }} />}
              </button>
            );
          })}
        </section>
      )}
      {choices.onlyOne.length > 0 && (
        <section aria-label={t("agentChipSectionOnlyOne")} data-testid="agent-chip-section-only-one" className="pt-2">
          <h3 className="label-sys px-2 pt-2 pb-1" style={{ color: C.textMuted }}>
            {t("agentChipSectionOnlyOne")}
          </h3>
          {choices.onlyOne.map((a) => (
            <button
              key={a.id}
              type="button"
              role="menuitem"
              data-testid="agent-chip-row-dimmed"
              data-agent={a.id}
              onClick={() => {
                close();
                onOpenOwnChat(a.id);
              }}
              className="w-full flex items-center px-2 py-1 min-h-touch rounded-md text-left cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
            >
              <AgentRowBody
                agent={a}
                dimmed
                after={t("agentChipOpensOwnChat")}
                withoutModel={t("agentChipOpensChat", { name: a.name })}
              />
            </button>
          ))}
        </section>
      )}
      {choices.canStart.length + choices.onlyOne.length === 0 && (
        <p className="px-2 py-2 text-sm" style={{ color: C.textMuted }}>
          {t("agentChipNone")}
        </p>
      )}
      <button
        type="button"
        role="menuitem"
        data-testid="agent-chip-new-group"
        onClick={() => {
          close();
          onNewGroup();
        }}
        className="w-full flex items-center gap-2 px-2 mt-2 min-h-touch rounded-md text-sm text-left cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
        style={{ color: C.textSecondary, borderTop: `1px solid ${C.borderSubtle}` }}
      >
        <Users size={15} aria-hidden="true" style={{ color: C.textMuted }} />
        {t("agentChipNewGroup")}
      </button>
    </div>
  );

  return (
    // No side padding here and no negative margin on the button: the two used
    // to cancel out, but the margin made this shrink-to-fit box 8 px narrower
    // than the name, which was cut ("With N…").
    <div data-testid="agent-chip" className="flex min-w-0 pb-1">
      <button
        ref={chipRef}
        type="button"
        data-testid="agent-chip-button"
        data-mode={!agent ? "none" : !known ? "pending" : !newChatsOn ? "off" : choices.canStart.some((a) => a.id === agent.id) ? "new" : "own"}
        aria-haspopup={phone ? "dialog" : "menu"}
        aria-expanded={open}
        aria-label={t("agentChipChange", { label })}
        onClick={() => setOpen((v) => !v)}
        className="inline-flex items-center gap-2 min-w-0 max-w-full min-h-touch px-2 rounded-md text-sm cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
        style={{ color: C.textSecondary }}
      >
        {agent && <ChipHarness harness={agent.harness} size={13} />}
        <span className="truncate">{label}</span>
        <ChevronDown size={14} aria-hidden="true" className="shrink-0" style={{ color: C.textMuted }} />
      </button>

      {phone ? (
        <ResponsiveModal open={open} onClose={close} aria-labelledby="agent-chip-title">
          <div className="flex flex-col min-h-0 pt-3 pb-2">
            <div className="flex items-center justify-between px-4">
              <h2 id="agent-chip-title" className="text-base font-semibold" style={{ color: C.textPrimary }}>
                {t("agentChipTitle")}
              </h2>
              <button
                type="button"
                onClick={close}
                aria-label={t("agentChipClose")}
                className="flex items-center justify-center w-11 h-11 -mr-2 rounded-md cursor-pointer"
                style={{ color: C.textMuted }}
              >
                <X size={17} aria-hidden="true" />
              </button>
            </div>
            <div className="overflow-y-auto min-h-0 px-2">{menu}</div>
          </div>
        </ResponsiveModal>
      ) : (
        popoverOpen && (
          <PopoverPortal>
            <div
              ref={menuRef}
              role="menu"
              aria-label={t("agentChipTitle")}
              className="w-72 rounded-lg overflow-y-auto z-50"
              style={{
                ...anchoredBoxStyle(menuStyle),
                backgroundColor: C.bgElevated,
                border: `1px solid ${C.border}`,
                boxShadow: "var(--shadow-elevated)",
              }}
            >
              {menu}
            </div>
          </PopoverPortal>
        )
      )}
    </div>
  );
}
