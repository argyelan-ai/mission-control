"use client";

import { useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkBreaks from "remark-breaks";
import { useLocale, useTranslations } from "next-intl";
import { useServerText } from "@/lib/serverText";
import { motion } from "framer-motion";
import {
  CheckCircle, XCircle, AlertTriangle, ShieldAlert,
  Image as ImageIcon, ExternalLink, HelpCircle, MessageSquare, PauseCircle,
  KeyRound,
  Settings,
  UserPlus,
  MessageSquarePlus,
  Power,
} from "lucide-react";
import Link from "next/link";
import { cn, timeAgo } from "@/lib/utils";
import { GlassCard } from "@/components/shared/GlassCard";
import { Pill } from "@/components/shared/Pill";
import { InstallRequestCard } from "./InstallRequestCard";
import { XPostApprovalCard } from "./XPostApprovalCard";
import { BENCH_RESULT_ACTION, BenchResultCard } from "./BenchResultCard";
import { benchEnabled } from "@/lib/benchLinks";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { C, alpha } from "@/lib/colors";
import type { Approval, AutonomyLevel } from "@/lib/types";

// ── Install Action Types ──────────────────────────────────────────────────────

export const INSTALL_ACTION_TYPES = new Set([
  "install_skill", "uninstall_skill",
  "install_plugin", "uninstall_plugin",
  "install_mcp", "uninstall_mcp",
]);

// ── Approval Type Config ─────────────────────────────────────────────────────

// labelKey resolves via t() at the render site (inbox.* namespace).
const APPROVAL_TYPE_CONFIG: Record<string, { labelKey: string; color: string; icon: typeof AlertTriangle }> = {
  // Types whose words come from a catalog code (services/approval_text.py):
  // a label too, so the badge never shows the raw action type.
  promote_approval: {
    labelKey: "typePromote",
    color: C.warning,
    icon: PauseCircle,
  },
  adr_gate: {
    labelKey: "typeAdrGate",
    color: C.warning,
    icon: ShieldAlert,
  },
  dependency_zombie: {
    labelKey: "typeDependencyZombie",
    color: C.warning,
    icon: AlertTriangle,
  },
  review_stuck: {
    labelKey: "typeReviewStuck",
    color: C.warning,
    icon: AlertTriangle,
  },
  lead_escalation: {
    labelKey: "typeLeadEscalation",
    color: C.warning,
    icon: AlertTriangle,
  },
  review_escalation: {
    labelKey: "typeReviewEscalation",
    color: C.warning,
    icon: AlertTriangle,
  },
  loop_gate: {
    labelKey: "typeLoopGate",
    color: C.warning,
    icon: PauseCircle,
  },
  group_gate: {
    labelKey: "typeGroupGate",
    color: C.warning,
    icon: PauseCircle,
  },
  import_persona: {
    labelKey: "typeImportPersona",
    color: C.accent,
    icon: UserPlus,
  },
  blocker_decision: {
    labelKey: "typeBlocker",
    color: C.error,
    icon: AlertTriangle,
  },
  visual_review: {
    labelKey: "typeVisualReview",
    color: C.accent,
    icon: ImageIcon,
  },
  dispatch_escalation: {
    labelKey: "typeDispatchEscalation",
    color: C.warning,
    icon: AlertTriangle,
  },
  recovery_failed: {
    labelKey: "typeRecoveryFailed",
    color: C.error,
    icon: ShieldAlert,
  },
  clarification_question: {
    labelKey: "typeClarification",
    color: C.accent,
    icon: HelpCircle,
  },
  // ADR-100 §6: two sessions exchanged 6 messages without the operator.
  comms_continue: {
    labelKey: "typeCommsContinue",
    color: C.warning,
    icon: PauseCircle,
  },
  // ADR-100 credential brake: an agent wants a secret right after a session message.
  credential_read: {
    labelKey: "typeCredentialRead",
    color: C.warning,
    icon: KeyRound,
  },
  config_change: {
    labelKey: "typeConfigChange",
    color: C.warning,
    icon: Settings,
  },
  // A lead asks to create a new agent; the card shows its scope list.
  spawn_agent: {
    labelKey: "typeSpawnAgent",
    color: C.warning,
    icon: UserPlus,
  },
  // ADR-110 §8 request kinds filed by an agent (the full card is PR 6).
  chat_send: {
    labelKey: "typeChatSend",
    color: C.warning,
    icon: MessageSquare,
  },
  chat_new: {
    labelKey: "typeChatNew",
    color: C.warning,
    icon: MessageSquarePlus,
  },
  host_wake: {
    labelKey: "typeHostWake",
    color: C.warning,
    icon: Power,
  },
};

/** The explicit scope list of an agent-creating card, or null when it has
 *  none (the backend then refuses the approve: an empty list would mean
 *  "all scopes"). */
export function spawnScopes(approval: Approval): string[] | null {
  if (approval.action_type !== "spawn_agent") return null;
  const raw = (approval.payload as { scopes?: unknown } | null)?.scopes;
  if (!Array.isArray(raw)) return null;
  const scopes = raw.filter((s): s is string => typeof s === "string" && s.length > 0);
  return scopes.length > 0 ? scopes : null;
}

/** What the new agent may do — shown in full, monospace, so the operator
 *  approves exactly this list. */
function SpawnScopeList({ scopes }: { scopes: string[] | null }) {
  const t = useTranslations("inbox");
  if (!scopes) {
    return (
      <p
        data-testid="spawn-scopes-missing"
        className="mt-3 p-3 rounded-xl text-xs"
        style={{ backgroundColor: alpha(C.warning, 0.06), border: `1px solid ${alpha(C.warning, 0.15)}`, color: C.textPrimary }}
      >
        {t("spawnScopesMissing")}
      </p>
    );
  }
  return (
    <div
      data-testid="spawn-scopes"
      className="mt-3 p-3 rounded-xl"
      style={{ backgroundColor: "var(--color-bg-surface)", border: "1px solid var(--color-border)" }}
    >
      <p className="text-xs mb-2" style={{ color: C.textMuted }}>
        {t("spawnScopesTitle", { count: scopes.length })}
      </p>
      <ul className="flex flex-wrap gap-2">
        {scopes.map((scope) => (
          <li
            key={scope}
            className="font-mono text-xs px-2 py-1 rounded-md break-all"
            style={{ backgroundColor: "var(--color-bg-elevated)", color: C.textPrimary, border: "1px solid var(--color-border)" }}
          >
            {scope}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** The session conversation behind a card: the message that triggered it,
 *  or — for the brake card itself — the paused conversation. */
function conversationOf(approval: Approval): string | null {
  if (approval.triggered_by?.thread_id) return approval.triggered_by.thread_id;
  if (approval.action_type === "comms_continue") {
    const id = (approval.payload as { thread_id?: unknown } | null)?.thread_id;
    return typeof id === "string" && id ? id : null;
  }
  return null;
}

/** "Triggered by a message from X" (ADR-100 §6) + the way to that
 *  conversation. Quiet on purpose: a source, not an alarm. */
function TriggerLine({ approval }: { approval: Approval }) {
  const t = useTranslations("inbox");
  const threadId = conversationOf(approval);
  const trigger = approval.triggered_by;
  if (!trigger && !threadId) return null;
  return (
    <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs" style={{ color: C.textMuted }}>
      {trigger && (
        <span data-testid="approval-triggered-by" className="flex items-center gap-2 min-w-0">
          <MessageSquare size={12} className="shrink-0" aria-hidden />
          <span className="min-w-0 break-words">
            {trigger.from ? t("triggeredBy", { from: trigger.from }) : t("triggeredByUnknown")}
          </span>
        </span>
      )}
      {threadId && (
        <Link
          href={`/inbox?tab=agents&c=${encodeURIComponent(threadId)}`}
          className="inline-flex items-center min-h-11 sm:min-h-0 font-medium underline underline-offset-2"
          style={{ color: C.textSecondary }}
        >
          {t("viewConversation")}
        </Link>
      )}
    </div>
  );
}

const AUTONOMY_COLORS: Record<string, string> = {
  L1: C.online,
  L2: C.warning,
  L3: C.error,
};

export const BLOCKER_TYPE_LABELS: Record<string, { labelKey: string; color: string }> = {
  missing_info: { labelKey: "blockerMissingInfo", color: C.warning },
  technical_problem: { labelKey: "blockerTechnical", color: C.error },
  decision_needed: { labelKey: "blockerDecision", color: C.accent },
  permission_needed: { labelKey: "blockerPermission", color: C.warning },
  dependency_blocked: { labelKey: "blockerDependency", color: C.textMuted },
  other: { labelKey: "blockerOther", color: C.textMuted },
};

// ── Approval Card ────────────────────────────────────────────────────────────

interface ApprovalCardProps {
  approval: Approval;
  onResolve: (status: "approved" | "rejected", note?: string) => void;
  loading?: boolean;
}

/** What the agent actually asks — the one line that belongs on top. */
export function leadText(
  approval: Approval,
  serverText?: (blob: unknown, fallback: string) => string,
): string {
  const p = (approval.payload ?? {}) as { question?: string; description?: string };
  const description = serverText ? serverText(approval.payload, approval.description ?? "") : approval.description;
  return (p.question || p.description || description || "").trim();
}

export function ApprovalCard({ approval, onResolve, loading }: ApprovalCardProps) {
  const t = useTranslations("inbox");
  const serverText = useServerText();
  const locale = useLocale();
  const [note, setNote] = useState("");
  // "Cancel task" fails the task and unassigns the agent — ask first.
  const [confirmCancel, setConfirmCancel] = useState(false);

  // Dispatch install/uninstall variants to dedicated card
  if (INSTALL_ACTION_TYPES.has(approval.action_type)) {
    return (
      <InstallRequestCard approval={approval} onResolve={onResolve} loading={loading} />
    );
  }

  // Dispatch X post drafts to the tweet-preview card (Benchmark Studio PR 2)
  if (approval.action_type === "x_post") {
    return (
      <XPostApprovalCard approval={approval} onResolve={onResolve} loading={loading} />
    );
  }

  // Bench W1: a finished test is a notice with a link, not a decision.
  if (benchEnabled && approval.action_type === BENCH_RESULT_ACTION) {
    return <BenchResultCard approval={approval} onResolve={onResolve} loading={loading} />;
  }

  const isBlocker = approval.action_type === "blocker_decision";
  const isSpawn = approval.action_type === "spawn_agent";
  const scopesOfSpawn = spawnScopes(approval);
  // An agent-creating card without an explicit scope list can only be rejected.
  const approveBlocked = isSpawn && !scopesOfSpawn;
  const typeConfig = APPROVAL_TYPE_CONFIG[approval.action_type];
  const label = typeConfig ? t(typeConfig.labelKey) : approval.action_type;
  const badgeColor = typeConfig?.color ?? C.textDim;
  const BadgeIcon = typeConfig?.icon ?? AlertTriangle;

  const blockedAgentName = isBlocker
    ? (approval.payload as { blocked_agent_name?: string } | null)?.blocked_agent_name
    : undefined;

  // The dialog is a sibling of the card, not a child: the card's `layout`
  // animation sets a transform on it, and a fixed-position dialog inside a
  // transformed parent is positioned relative to that parent and jumps.
  return (
    <>
    <motion.div
      layout
      initial={{ opacity: 0, x: -8 }}
      animate={{ opacity: 1, x: 0 }}
      exit={{ opacity: 0, x: 8, height: 0 }}
    >
      <GlassCard
        className="p-4"
        glow={alpha(badgeColor, 0.07)}
        data-testid="approval-card"
      >
        {/* Header */}
        <div className="flex items-start justify-between gap-4">
          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <span
                className="text-[11px] px-2 py-0.5 rounded-lg font-medium flex items-center gap-1.5"
                style={{
                  backgroundColor: alpha(badgeColor, 0.09),
                  color: badgeColor,
                  border: `1px solid ${alpha(badgeColor, 0.19)}`,
                }}
              >
                <BadgeIcon size={12} /> {label}
              </span>

              {approval.autonomy_level && (
                <Pill
                  color={AUTONOMY_COLORS[approval.autonomy_level] ?? C.textDim}
                  size="sm"
                >
                  {approval.autonomy_level}
                </Pill>
              )}

              {approval.confidence !== null && approval.confidence !== undefined && (
                <span className="text-[10px] text-[var(--color-text-muted)]">
                  {t("confidencePct", { pct: Math.round((approval.confidence) * 100) })}
                </span>
              )}

              <span className="text-[10px] ml-auto text-[var(--color-text-muted)]">
                {timeAgo(approval.created_at, locale)}
              </span>
            </div>

            <div className="text-sm mt-2.5 prose-comment text-[var(--color-text-primary)]">
              <ReactMarkdown remarkPlugins={[remarkBreaks]}>
                {serverText(approval.payload, approval.description ?? "")}
              </ReactMarkdown>
            </div>

            <TriggerLine approval={approval} />

            {isSpawn && <SpawnScopeList scopes={scopesOfSpawn} />}

            {/* Blocker details */}
            {isBlocker && approval.payload && (() => {
              const p = approval.payload as {
                blocked_agent_name?: string;
                blocker_type?: string;
                description?: string;
                question?: string;
                project_name?: string;
                task_title?: string;
                blocker_comment?: string;
              };
              const blockerType = BLOCKER_TYPE_LABELS[p.blocker_type ?? "other"] ?? BLOCKER_TYPE_LABELS.other;

              return (
                <div className="mt-3 p-3 rounded-xl space-y-2" style={{ backgroundColor: alpha(C.error, 0.06), border: `1px solid ${alpha(C.error, 0.15)}` }}>
                  {(p.project_name || p.task_title) && (
                    <p className="text-[10px] text-[var(--color-text-muted)]">
                      {p.project_name && <span>{p.project_name}</span>}
                      {p.project_name && p.task_title && <span> · </span>}
                      {p.task_title && <span>{p.task_title}</span>}
                    </p>
                  )}
                  <span className="inline-block text-[10px] px-2 py-0.5 rounded-sm font-medium" style={{ backgroundColor: alpha(blockerType.color, 0.09), color: blockerType.color, border: `1px solid ${alpha(blockerType.color, 0.19)}` }}>
                    {t(blockerType.labelKey)}
                  </span>
                  {p.description && (
                    <div className="text-[12px] prose-comment text-[var(--color-text-primary)]">
                      <ReactMarkdown remarkPlugins={[remarkBreaks]}>{p.description}</ReactMarkdown>
                    </div>
                  )}
                  {p.question && (
                    <div className="text-[12px] italic prose-comment" style={{ color: C.accent }}>
                      <ReactMarkdown remarkPlugins={[remarkBreaks]}>{p.question}</ReactMarkdown>
                    </div>
                  )}
                  {!p.description && p.blocker_comment && (
                    <div className="prose-comment text-[11px] text-[var(--color-text-secondary)]">
                      <ReactMarkdown remarkPlugins={[remarkBreaks]}>{p.blocker_comment}</ReactMarkdown>
                    </div>
                  )}
                </div>
              );
            })()}

            {/* Clarification question */}
            {approval.action_type === "clarification_question" && approval.payload && (() => {
              const p = approval.payload as {
                asking_agent_name?: string;
                task_title?: string;
                project_name?: string;
                question?: string;
                options?: string[];
              };

              return (
                <div className="mt-3 p-3 rounded-xl space-y-2" style={{ backgroundColor: alpha(C.accent, 0.06), border: `1px solid ${alpha(C.accent, 0.15)}` }}>
                  {(p.project_name || p.task_title) && (
                    <p className="text-[10px] text-[var(--color-text-muted)]">
                      {p.project_name && <span>{p.project_name}</span>}
                      {p.project_name && p.task_title && <span> · </span>}
                      {p.task_title && <span>{p.task_title}</span>}
                    </p>
                  )}
                  <div className="text-[12px] font-medium prose-comment text-[var(--color-text-primary)]">
                    <ReactMarkdown remarkPlugins={[remarkBreaks]}>{p.question}</ReactMarkdown>
                  </div>
                  {p.options && p.options.length > 0 && (
                    <div className="flex flex-wrap gap-1.5 mt-1">
                      {p.options.map((opt, i) => (
                        <button key={i} onClick={() => setNote(opt)} className="text-[11px] px-2.5 py-1 rounded-lg cursor-pointer transition-all" style={{ backgroundColor: note === opt ? alpha(C.accent, 0.2) : "var(--color-bg-elevated)", color: note === opt ? C.accent : "var(--color-text-secondary)", border: `1px solid ${note === opt ? alpha(C.accent, 0.4) : "var(--color-border)"}` }}>
                          {opt}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              );
            })()}

            {/* Visual review screenshots */}
            {approval.action_type === "visual_review" && approval.payload && (() => {
              const payload = approval.payload as { screenshots?: string[]; preview_url?: string };
              return (
                <div className="mt-3 space-y-2">
                  <div className="flex gap-2 flex-wrap">
                    {payload.screenshots?.map((src, i) => (
                      <a
                        key={i}
                        href={src}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="block w-44 h-28 rounded-xl overflow-hidden transition-all hover:ring-2 hover:ring-[var(--color-accent)]/30"
                        style={{ border: "1px solid var(--color-border)" }}
                      >
                        <img src={src} alt={t("screenshotAlt", { num: i + 1 })} className="w-full h-full object-cover" />
                      </a>
                    ))}
                  </div>
                  {payload.preview_url && (
                    <a
                      href={payload.preview_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1.5 text-sm transition-colors"
                      style={{ color: "var(--color-accent-light)" }}
                    >
                      <ExternalLink size={13} /> {t("openPreview")}
                    </a>
                  )}
                </div>
              );
            })()}
          </div>
        </div>

        {/* Blocker / clarification note input */}
        {(isBlocker || approval.action_type === "clarification_question") && (
          <div className="mt-3">
            <textarea
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder={t("agentInstructionPlaceholder")}
              rows={2}
              className="w-full px-3 py-2.5 rounded-xl text-[12px] outline-none resize-none"
              style={{
                backgroundColor: "var(--color-bg-surface)",
                color: "var(--color-text-primary)",
                border: "1px solid var(--color-border)",
              }}
            />
          </div>
        )}

        {/* Actions */}
        <div
          className="flex items-center gap-4 mt-3 pt-3 border-t"
          style={{ borderColor: "var(--color-border)" }}
        >
          <button
            onClick={() => onResolve("approved", note || undefined)}
            disabled={loading || approveBlocked}
            className="flex items-center gap-1.5 text-[12px] px-3.5 py-2 min-h-[44px] sm:min-h-0 rounded-xl cursor-pointer transition-all disabled:opacity-50"
            style={{
              backgroundColor: alpha(C.online, 0.12),
              color: C.online,
              border: `1px solid ${alpha(C.online, 0.25)}`,
            }}
          >
            <CheckCircle size={13} /> {approval.action_type === "clarification_question" ? t("reply") : isBlocker ? t("unblock") : t("approve")}
          </button>
          {approval.action_type !== "clarification_question" && (
            <button
              onClick={() =>
                isBlocker ? setConfirmCancel(true) : onResolve("rejected", note || undefined)
              }
              disabled={loading}
              className="flex items-center gap-1.5 text-[12px] px-3.5 py-2 min-h-[44px] sm:min-h-0 rounded-xl cursor-pointer transition-all disabled:opacity-50"
              style={{
                backgroundColor: alpha(C.error, 0.12),
                color: C.error,
                border: `1px solid ${alpha(C.error, 0.25)}`,
              }}
            >
              <XCircle size={13} /> {isBlocker ? t("cancelTask") : t("reject")}
            </button>
          )}
        </div>
      </GlassCard>
    </motion.div>

      <ConfirmDialog
        open={confirmCancel}
        kicker={t("cancelTaskKicker")}
        title={t("cancelTaskTitle")}
        body={
          blockedAgentName
            ? t("cancelTaskBodyNamed", { agent: blockedAgentName })
            : t("cancelTaskBody")
        }
        confirmLabel={t("cancelTaskConfirm")}
        cancelLabel={t("cancelTaskKeep")}
        loading={loading}
        onConfirm={() => {
          setConfirmCancel(false);
          onResolve("rejected", note || undefined);
        }}
        onCancel={() => setConfirmCancel(false)}
      />
    </>
  );
}
