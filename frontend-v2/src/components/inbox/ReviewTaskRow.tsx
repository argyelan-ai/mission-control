"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { motion, AnimatePresence } from "framer-motion";
import {
  CheckCircle, XCircle, ChevronDown, ChevronRight,
  ExternalLink, MessageSquare, Pause, UserCheck,
} from "lucide-react";
import ReactMarkdown from "react-markdown";
import { useLocale, useTranslations } from "next-intl";
import { cn, timeAgo } from "@/lib/utils";
import { api } from "@/lib/api";
import { GlassCard } from "@/components/shared/GlassCard";
import { Pill } from "@/components/shared/Pill";
import { CommentCard } from "@/components/task/CommentCard";
import { C, alpha } from "@/lib/colors";
import Link from "next/link";
import type { Task, Agent } from "@/lib/types";
import { EntityIcon } from "@/components/shared/EntityIcon";
import { isSelfReviewStall } from "@/lib/reviewRouting";
import { headListLine, isHeadActive, type HeadRun } from "@/lib/heads";
import { chatEntryHref } from "@/lib/chatHistory";

// ── Review Task Row ──────────────────────────────────────────────────────────

interface ReviewTaskRowProps {
  task: Task;
  boardId: string;
  agent?: Agent;
  agentMap: Record<string, Agent>;
  /** The head that finished this card, or `null`/absent without one
   *  (heads-sichtbar PR 3, bauplan §4) — looked up ONCE by the caller
   *  (`useHeadRuns().byTask`), never queried per row. */
  headRun?: HeadRun | null;
  onDecision: (decision: "approve" | "request_changes" | "hold", comment: string) => void;
  loading?: boolean;
}

export function ReviewTaskRow({
  task,
  boardId,
  agent,
  agentMap,
  headRun,
  onDecision,
  loading,
}: ReviewTaskRowProps) {
  const t = useTranslations("inbox");
  const tHeads = useTranslations("heads");
  const tTasks = useTranslations("tasks");
  const locale = useLocale();
  const [expanded, setExpanded] = useState(false);
  const [showRejectInput, setShowRejectInput] = useState(false);
  const [rejectComment, setRejectComment] = useState("");
  const [showApproveInput, setShowApproveInput] = useState(false);
  const [approveComment, setApproveComment] = useState("");

  const { data: comments } = useQuery({
    queryKey: ["task-comments", boardId, task.id],
    queryFn: () => api.tasks.comments.list(boardId, task.id),
    enabled: expanded,
  });

  const priorityColor =
    task.priority === "critical" ? C.error :
    task.priority === "high" ? C.warning :
    C.textMuted;

  // W2 (PR #514 Rex review): reviewer === developer of this card → backend
  // skipped the handoff, so this card landed here (operator/Lead's list)
  // without ever having human_review_required set. Say why.
  const selfReviewStall = !task.human_review_required && isSelfReviewStall(task);

  // A head only OWNS this card's chip while it is still active, or while
  // nobody else has been assigned (review fix round 5 — mirrors the same
  // rule in TaskDetailBody's Agent property): an ENDED head run must not
  // keep hiding a real `assigned_agent_id` the operator picked afterward.
  const showHeadChip = headRun != null && (!agent || isHeadActive(headRun));
  // Nobody holds the operator's review: name the agent that delivered the
  // card (round-2 Q5) instead of showing no agent at all.
  const deliverer = !agent && task.delivered_by_agent_id ? agentMap[task.delivered_by_agent_id] : undefined;

  return (
    <motion.div
      layout
      initial={{ opacity: 0, x: -8 }}
      animate={{ opacity: 1, x: 0 }}
      exit={{ opacity: 0, x: 8, height: 0 }}
    >
      <GlassCard className="p-4">
        {/* Header — review fix round 7, finding 3: a `role="button"` div
            wrapping the head chip `<Link>` made the whole header (chip text
            included) the button's accessible name and nested a link inside
            a button (axe `nested-interactive`, confirmed via axe-core on
            `review-row-header`). TaskRow.tsx's own pattern avoids this on
            purpose (see its comment): a real `<button>` only around the
            chevron+title line, stretched over the whole header via
            `after:absolute after:inset-0` against this `relative` ancestor,
            with the chip `Link` raised above it (`relative z-[1]`) so it
            stays independently clickable/focusable and out of the button's
            accessible name. */}
        <div className="flex items-start justify-between gap-4 relative">
          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <Pill color={C.accent} size="sm">{tTasks("statusReview")}</Pill>
              {task.human_review_required && (
                <span
                  className="text-[10px] font-medium px-2 py-1 rounded-sm inline-flex items-center gap-1"
                  style={{
                    color: C.accent,
                    backgroundColor: alpha(C.accent, 0.1),
                    border: `1px solid ${alpha(C.accent, 0.25)}`,
                  }}
                >
                  <UserCheck size={10} /> {t("yourReview")}
                </span>
              )}
              {selfReviewStall && (
                <span
                  className="text-[10px] font-medium px-2 py-1 rounded-sm inline-flex items-center gap-1"
                  data-testid="self-review-stall-badge"
                  style={{
                    color: C.warning,
                    backgroundColor: alpha(C.warning, 0.1),
                    border: `1px solid ${alpha(C.warning, 0.25)}`,
                  }}
                >
                  <UserCheck size={10} /> {t("selfReviewStall", { agent: agent?.name ?? "—" })}
                </span>
              )}
              <span
                className="text-[10px] uppercase font-semibold"
                style={{ color: priorityColor }}
              >
                {task.priority}
              </span>
              {/* A head owns the card before `assigned_agent_id` ever does
                  (anhang.md A11: that field stays NULL while a head runs) —
                  the two chips are mutually exclusive in practice, named
                  once each (K3). The head chip itself sits in its own row
                  under the title now (mockup C-inbox, review fix round 5):
                  inline here it pushed "… ago" onto a line of its own. */}
              {!showHeadChip && agent && (
                <span className="text-[11px] text-[var(--color-text-muted)]">
                  <EntityIcon value={agent.emoji} size={14} className="inline-block align-[-2px] mr-1" />{agent.name}
                </span>
              )}
              {!showHeadChip && deliverer && (
                <span className="text-xs text-[var(--color-text-muted)]" data-testid="review-row-deliverer">
                  <EntityIcon value={deliverer.emoji} size={14} className="inline-block align-[-2px] mr-1" />
                  {t("deliveredBy", { agent: deliverer.name })}
                </span>
              )}
              <span className="text-[10px] ml-auto text-[var(--color-text-muted)]">
                {timeAgo(task.updated_at, locale)}
              </span>
            </div>
            <button
              type="button"
              onClick={() => setExpanded(!expanded)}
              aria-expanded={expanded}
              data-testid="review-row-header"
              className="flex items-center gap-2 mt-2 w-full text-left cursor-pointer after:absolute after:inset-0 after:content-['']"
            >
              {expanded ? (
                <ChevronDown size={14} className="text-[var(--color-text-muted)] shrink-0" />
              ) : (
                <ChevronRight size={14} className="text-[var(--color-text-muted)] shrink-0" />
              )}
              <p className="text-sm font-medium text-[var(--color-text-primary)]">
                {task.title}
              </p>
            </button>
            {showHeadChip && headRun && (
              <Link
                href={chatEntryHref("head", headRun.run_id)}
                onClick={(e) => e.stopPropagation()}
                className="relative z-[1] inline-flex items-center gap-1 text-xs mt-1 ml-6 cursor-pointer underline-offset-2 hover:underline pointer-coarse:min-h-[44px]"
                style={{ color: C.textMuted }}
                data-testid="review-row-head-chip"
              >
                {headListLine(headRun, tHeads, locale)}
                <ChevronRight size={11} aria-hidden />
              </Link>
            )}
            {!expanded && task.description && (
              <p className="text-[11px] mt-1 ml-6 line-clamp-2 text-[var(--color-text-secondary)]">
                {task.description}
              </p>
            )}
          </div>
        </div>

        {/* Expanded */}
        <AnimatePresence>
          {expanded && (
            <motion.div
              initial={{ height: 0, opacity: 0 }}
              animate={{ height: "auto", opacity: 1 }}
              exit={{ height: 0, opacity: 0 }}
              transition={{ duration: 0.2 }}
              className="overflow-hidden"
            >
              {/* Description */}
              {task.description && (
                <div
                  className="mt-3 ml-6 p-3 rounded-xl prose-description"
                  style={{
                    backgroundColor: "var(--color-bg-surface)",
                    border: "1px solid var(--color-border-subtle)",
                  }}
                >
                  <ReactMarkdown>{task.description}</ReactMarkdown>
                </div>
              )}

              {/* Comments */}
              {comments && comments.length > 0 && (
                <div className="mt-3 ml-6 flex flex-col gap-2">
                  <div className="text-[10px] font-semibold uppercase tracking-wider text-[var(--color-text-muted)] mb-1">
                    {t("historyCount", { count: comments.length })}
                  </div>
                  {comments.map((c) => (
                    <CommentCard key={c.id} comment={c} agentMap={agentMap} />
                  ))}
                </div>
              )}

              {comments && comments.length === 0 && (
                <div className="mt-3 ml-6 text-[11px] text-[var(--color-text-muted)]">
                  {t("noCommentsYet")}
                </div>
              )}

              {/* Link to tasks */}
              <div className="mt-3 ml-6">
                <Link
                  href="/tasks"
                  className="inline-flex items-center gap-1 text-[11px] transition-colors"
                  style={{ color: C.accent }}
                >
                  <ExternalLink size={11} /> {t("viewInTasks")}
                </Link>
              </div>
            </motion.div>
          )}
        </AnimatePresence>

        {/* Actions */}
        <div
          className="flex flex-col gap-2 mt-3 pt-3 border-t"
          style={{ borderColor: "var(--color-border)" }}
        >
          {/* Review Decision Badge */}
          {task.review_decision && (
            <div
              className="text-[10px] font-medium px-2 py-1 rounded-lg inline-flex items-center gap-1 self-start"
              style={{
                color:
                  task.review_decision === "approved" ? C.online :
                  task.review_decision === "hold" ? C.warning :
                  C.error,
                backgroundColor:
                  task.review_decision === "approved" ? alpha(C.online, 0.1) :
                  task.review_decision === "hold" ? alpha(C.warning, 0.1) :
                  alpha(C.error, 0.1),
              }}
            >
              {task.review_decision === "approved" ? t("decisionApproved") :
               task.review_decision === "hold" ? t("decisionHold") :
               t("decisionChanges")}
            </div>
          )}

          {/* Wraps on a narrow phone: three labelled buttons are wider than
              390 px ("Hold" ran off the screen, round-2 t4 S3). */}
          <div className="flex items-center gap-2 flex-wrap">
            <button
              onClick={() => {
                setShowApproveInput(!showApproveInput);
                setShowRejectInput(false);
              }}
              disabled={loading}
              className="flex items-center gap-1.5 text-[12px] px-3.5 py-2 rounded-xl cursor-pointer transition-all disabled:opacity-50"
              style={{
                backgroundColor: alpha(C.online, 0.12),
                color: C.online,
                border: `1px solid ${alpha(C.online, 0.25)}`,
              }}
            >
              <CheckCircle size={13} /> {t("approve")}
            </button>
            <button
              onClick={() => {
                setShowRejectInput(!showRejectInput);
                setShowApproveInput(false);
              }}
              disabled={loading}
              className="flex items-center gap-1.5 text-[12px] px-3.5 py-2 rounded-xl cursor-pointer transition-all disabled:opacity-50"
              style={{
                backgroundColor: alpha(C.error, 0.12),
                color: C.error,
                border: `1px solid ${alpha(C.error, 0.25)}`,
              }}
            >
              <XCircle size={13} /> {t("reject")}
            </button>
            <button
              onClick={() => onDecision("hold", "On hold -- waiting for clarification")}
              disabled={loading}
              className="flex items-center gap-1.5 text-[12px] px-3.5 py-2 rounded-xl cursor-pointer transition-all disabled:opacity-50"
              style={{
                backgroundColor: alpha(C.warning, 0.12),
                color: C.warning,
                border: `1px solid ${alpha(C.warning, 0.25)}`,
              }}
            >
              <Pause size={13} /> {t("hold")}
            </button>
          </div>

          {/* Approve input */}
          {showApproveInput && (
            <div className="flex gap-2">
              <input
                value={approveComment}
                onChange={(e) => setApproveComment(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && approveComment.trim()) {
                    onDecision("approve", approveComment.trim());
                    setApproveComment("");
                    setShowApproveInput(false);
                  }
                }}
                placeholder={t("approveReasonPlaceholder")}
                aria-label={t("approveComment")}
                className="flex-1 px-3 py-2 rounded-xl text-[12px] outline-none"
                style={{
                  backgroundColor: "var(--color-bg-surface)",
                  color: "var(--color-text-primary)",
                  border: "1px solid var(--color-border)",
                }}
                autoFocus
              />
              <button
                onClick={() => {
                  if (approveComment.trim()) {
                    onDecision("approve", approveComment.trim());
                    setApproveComment("");
                    setShowApproveInput(false);
                  }
                }}
                className="p-2 rounded-xl cursor-pointer"
                style={{ backgroundColor: C.online, color: C.onAccent }}
              >
                <CheckCircle size={14} />
              </button>
            </div>
          )}

          {/* Reject input */}
          {showRejectInput && (
            <div className="flex gap-2">
              <input
                value={rejectComment}
                onChange={(e) => setRejectComment(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && rejectComment.trim()) {
                    onDecision("request_changes", rejectComment.trim());
                    setRejectComment("");
                    setShowRejectInput(false);
                  }
                }}
                placeholder={t("rejectFeedbackPlaceholder")}
                aria-label={t("rejectComment")}
                className="flex-1 px-3 py-2 rounded-xl text-[12px] outline-none"
                style={{
                  backgroundColor: "var(--color-bg-surface)",
                  color: "var(--color-text-primary)",
                  border: "1px solid var(--color-border)",
                }}
                autoFocus
              />
              <button
                onClick={() => {
                  if (rejectComment.trim()) {
                    onDecision("request_changes", rejectComment.trim());
                    setRejectComment("");
                    setShowRejectInput(false);
                  }
                }}
                className="p-2 rounded-xl cursor-pointer"
                style={{ backgroundColor: C.error, color: C.onAccent }}
              >
                <MessageSquare size={14} />
              </button>
            </div>
          )}
        </div>
      </GlassCard>
    </motion.div>
  );
}
