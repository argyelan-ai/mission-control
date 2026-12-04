"use client";

import React from "react";
import { useLocale, useTranslations } from "next-intl";
import ReactMarkdown from "react-markdown";
import remarkBreaks from "remark-breaks";
import { CHECKLIST_SECTION, INTRO_SECTION, parseComment, type ParsedComment } from "@/lib/parseComment";
import { statusLabelKey } from "@/lib/taskDetail/statusLabels";
import { timeAgo } from "@/lib/utils";
import type { TaskComment } from "@/lib/types";
import { C, STATUS_TEXT, LANE, alpha } from "@/lib/colors";

// ── Types ──────────────────────────────────────────────────────────────────────

type CommentType =
  | "progress"
  | "blocker"
  | "feedback"
  | "resolution"
  | "checkpoint"
  | "handoff"
  | "message"
  | "reflection"
  | "needs_decision"
  | "waiting_on_callback"
  | "chat_reply";

interface CommentCardProps {
  comment: TaskComment;
  agentMap?: Record<string, { name: string; emoji: string | null }>;
}

// ── Constants ──────────────────────────────────────────────────────────────────

const TYPE_COLORS: Record<CommentType, string> = {
  progress: C.online,
  checkpoint: C.accent,
  blocker: C.error,
  feedback: C.warning,
  resolution: C.online,
  handoff: C.accent,
  message: "transparent",
  reflection: STATUS_TEXT.info,
  needs_decision: C.warning,
  waiting_on_callback: C.warning,
  chat_reply: C.textSecondary,
};


const STATUS_PILL_COLORS: Record<string, { bg: string; text: string }> = {
  blocked: { bg: alpha(C.error, 0.15), text: C.error },
  failed: { bg: alpha(C.error, 0.15), text: C.error },
  done: { bg: alpha(C.online, 0.15), text: C.online },
  in_progress: { bg: alpha(LANE.in_progress, 0.15), text: LANE.in_progress },
  review: { bg: alpha(C.warning, 0.15), text: C.warning },
  inbox: { bg: alpha(C.textSecondary, 0.15), text: C.textSecondary },
  user_test: { bg: C.accentSubtle, text: C.accent },
  waiting: { bg: alpha(LANE.waiting, 0.15), text: LANE.waiting },
  aborted: { bg: alpha(C.textMuted, 0.15), text: C.textMuted },
};

// ── Helpers ────────────────────────────────────────────────────────────────────

function resolveType(comment: TaskComment): CommentType {
  const ct = comment.comment_type;
  if (ct && ct in TYPE_COLORS) return ct as CommentType;
  return "message";
}

type AuthorKind = "user" | "agent" | "system";

type Translate = ReturnType<typeof useTranslations>;

/** `t` is the root translator: author words come from shared keys. */
function resolveAuthor(
  t: Translate,
  comment: TaskComment,
  agentMap?: Record<string, { name: string; emoji: string | null }>
): { label: string; kind: AuthorKind } {
  if (comment.author_type === "user") {
    return { label: t("tasks.comment.authorYou"), kind: "user" };
  }

  if (comment.author_type === "system") {
    return { label: `⚙ ${t("chat.event.system")}`, kind: "system" };
  }

  const name = comment.author_agent_name;
  const emoji = comment.author_agent_emoji;
  if (name) {
    return { label: `${emoji || ""} ${name}`.trim(), kind: "agent" };
  }

  if (agentMap && comment.author_agent_id) {
    const agent = agentMap[comment.author_agent_id];
    if (agent) {
      return {
        label: `${agent.emoji || ""} ${agent.name}`.trim(),
        kind: "agent",
      };
    }
  }

  return { label: t("tasks.detail.factAgent"), kind: "agent" };
}

/** Renders status transitions like "blocked -> done" as coloured pills with translated labels. */
function renderContentWithStatusPills(text: string, statusText: (status: string) => string): React.ReactNode[] {
  const transitionPattern =
    /\b(inbox|in_progress|review|user_test|waiting|done|blocked|failed|aborted)\s*(?:->|-->|→)\s*(inbox|in_progress|review|user_test|waiting|done|blocked|failed|aborted)\b/g;

  const parts: React.ReactNode[] = [];
  let lastIndex = 0;
  let m: RegExpExecArray | null;

  while ((m = transitionPattern.exec(text)) !== null) {
    if (m.index > lastIndex) {
      parts.push(text.slice(lastIndex, m.index));
    }

    const from = m[1];
    const to = m[2];
    const fromColors = STATUS_PILL_COLORS[from] || STATUS_PILL_COLORS.inbox;
    const toColors = STATUS_PILL_COLORS[to] || STATUS_PILL_COLORS.inbox;

    parts.push(
      <span key={`transition-${m.index}`} style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
        <span
          style={{
            display: "inline-block",
            padding: "1px 8px",
            borderRadius: 9999,
            fontSize: 11,
            fontWeight: 600,
            letterSpacing: "0.02em",
            background: fromColors.bg,
            color: fromColors.text,
          }}
        >
          {statusText(from)}
        </span>
        <span style={{ color: C.textMuted, fontSize: 11 }}>&rarr;</span>
        <span
          style={{
            display: "inline-block",
            padding: "1px 8px",
            borderRadius: 9999,
            fontSize: 11,
            fontWeight: 600,
            letterSpacing: "0.02em",
            background: toColors.bg,
            color: toColors.text,
          }}
        >
          {statusText(to)}
        </span>
      </span>
    );

    lastIndex = m.index + m[0].length;
  }

  if (lastIndex < text.length) {
    parts.push(text.slice(lastIndex));
  }

  if (parts.length === 1 && typeof parts[0] === "string") {
    return [];
  }

  return parts;
}

// ── Sub-Components ─────────────────────────────────────────────────────────────

function TypeBadge({ type, color, label, hint }: { type: CommentType; color: string; label: string; hint?: string }) {
  if (type === "message") return null;

  return (
    <span
      data-testid="comment-type-badge"
      title={hint}
      style={{
        display: "inline-block",
        padding: "2px 8px",
        borderRadius: 9999,
        fontSize: 10,
        fontWeight: 700,
        textTransform: "uppercase",
        letterSpacing: "0.06em",
        color: color,
        background: alpha(color, 0.08), // ≤8 %: the badge text stays AA on a tinted card
        border: `1px solid ${alpha(color, 0.2)}`,
      }}
    >
      {label}
    </span>
  );
}

function SectionLabel({ label }: { label: string }) {
  return (
    <div
      style={{
        fontSize: 10,
        fontWeight: 700,
        textTransform: "uppercase",
        letterSpacing: "0.06em",
        color: C.accent,
        marginBottom: 4,
      }}
    >
      {label}
    </div>
  );
}

function SectionContent({ content }: { content: string }) {
  const t = useTranslations("tasks");
  const pills = renderContentWithStatusPills(content, (status) => {
    const key = statusLabelKey(status);
    return key ? t(key) : status;
  });
  if (pills.length > 0) {
    return (
      <div
        style={{
          fontSize: 13,
          color: C.textSecondary,
          lineHeight: 1.65,
        }}
      >
        {pills}
      </div>
    );
  }

  return (
    <div className="prose-comment">
      <ReactMarkdown remarkPlugins={[remarkBreaks]}>{content}</ReactMarkdown>
    </div>
  );
}

function ChecklistSection({ content }: { content: string }) {
  const lines = content.split("\n");

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
      {lines.map((line, i) => {
        const checkMatch = line.match(/^\s*-\s*\[(x| )\]\s*(.*)/i);
        if (!checkMatch) {
          if (line.trim()) {
            return (
              <div key={i} className="prose-comment">
                <ReactMarkdown remarkPlugins={[remarkBreaks]}>{line}</ReactMarkdown>
              </div>
            );
          }
          return null;
        }

        const checked = checkMatch[1].toLowerCase() === "x";
        const text = checkMatch[2];

        return (
          <div
            key={i}
            style={{
              display: "flex",
              alignItems: "flex-start",
              gap: 8,
              fontSize: 13,
              color: checked ? C.textSecondary : C.textSecondary,
              lineHeight: 1.5,
            }}
          >
            <span
              style={{
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                width: 16,
                height: 16,
                marginTop: 2,
                borderRadius: 4,
                flexShrink: 0,
                border: checked
                  ? `1.5px solid ${C.online}`
                  : `1.5px solid ${alpha(C.overlay, 0.2)}`,
                background: checked
                  ? alpha(C.online, 0.15)
                  : "transparent",
                color: C.online,
                fontSize: 10,
                fontWeight: 700,
              }}
            >
              {checked ? "✓" : ""}
            </span>
            <span
              style={{
                textDecoration: checked ? "line-through" : "none",
                opacity: checked ? 0.7 : 1,
              }}
            >
              {text}
            </span>
          </div>
        );
      })}
    </div>
  );
}

function StructuredBody({ parsed }: { parsed: ParsedComment }) {
  const t = useTranslations("tasks");
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      {parsed.sections.map((section, i) => {
        const hasChecklist = /^\s*-\s*\[(x| )\]/im.test(section.content);

        return (
          <div key={i}>
            {section.label !== INTRO_SECTION && (
              <SectionLabel label={section.label === CHECKLIST_SECTION ? t("checklist") : section.label} />
            )}
            {hasChecklist ? (
              <ChecklistSection content={section.content} />
            ) : (
              <SectionContent content={section.content} />
            )}
          </div>
        );
      })}
    </div>
  );
}

// ── Main Component ─────────────────────────────────────────────────────────────

export function CommentCard({ comment, agentMap }: CommentCardProps) {
  const locale = useLocale();
  const t = useTranslations("tasks");
  const tRoot = useTranslations();
  const type = resolveType(comment);
  // The agent's chat answering on the card: tagged, so it never reads as a
  // comment of the run (it is no activity — backend NOT_ACTIVITY_COMMENT_TYPES).
  const isChatReply = type === "chat_reply";
  const color = TYPE_COLORS[type];
  const author = resolveAuthor(tRoot, comment, agentMap);
  const parsed = parseComment(comment.content, comment.comment_type);
  const isReflection = type === "reflection";
  const isWaitingCallback = type === "waiting_on_callback";
  const isSystem = author.kind === "system";

  // Background tint for special types
  let bgTint = alpha(C.overlay, 0.03);
  if (type === "blocker") bgTint = alpha(C.error, 0.03);
  if (type === "resolution") bgTint = alpha(C.online, 0.02);
  if (isReflection) bgTint = alpha(C.info, 0.04);
  if (isWaitingCallback) bgTint = alpha(C.warning, 0.04);
  if (isSystem) bgTint = alpha(C.textSecondary, 0.05);

  const leftBorderColor = isSystem ? C.textMuted : color;
  const leftBorderStyle = isSystem ? "dashed" : "solid";

  return (
    <div
      style={{
        position: "relative",
        background: bgTint,
        borderRadius: 12,
        border: `1px solid ${C.border}`,
        borderLeft:
          leftBorderColor !== "transparent"
            ? `3px ${leftBorderStyle} ${leftBorderColor}`
            : `1px solid ${C.border}`,
        overflow: "hidden",
      }}
    >
      {/* Top highlight line */}
      <div
        style={{
          position: "absolute",
          top: 0,
          left: 0,
          right: 0,
          height: 1,
          background: `linear-gradient(90deg, transparent, var(--color-bg-elevated) 30%, ${alpha(C.overlay, 0.1)} 50%, ${alpha(C.overlay, 0.06)} 70%, transparent)`,
          pointerEvents: "none",
        }}
      />

      {/* Header */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 8,
          padding: "10px 14px",
          borderBottom: `1px solid ${C.borderSubtle}`,
        }}
      >
        <TypeBadge
          type={type}
          color={color}
          label={isChatReply ? t("chatReply.label") : t(`comment.type.${type}`)}
          hint={isChatReply ? t("chatReply.hint") : undefined}
        />
        {isSystem && (
          <span
            style={{
              display: "inline-block",
              padding: "2px 8px",
              borderRadius: 9999,
              fontSize: 10,
              fontWeight: 700,
              textTransform: "uppercase",
              letterSpacing: "0.06em",
              color: C.textSecondary,
              background: alpha(C.textSecondary, 0.12),
              border: `1px solid ${alpha(C.textSecondary, 0.25)}`,
            }}
            title={t("comment.autoHint")}
          >
            {t("comment.auto")}
          </span>
        )}

        <span
          style={{
            fontSize: 12,
            fontWeight: 500,
            color:
              author.kind === "user"
                ? C.accent
                : author.kind === "system"
                  ? C.textSecondary
                  : C.textPrimary,
            fontStyle: author.kind === "system" ? "italic" : "normal",
          }}
        >
          {author.kind === "user"
            ? `👤 ${author.label}`
            : author.label}
        </span>

        <span
          style={{
            marginLeft: "auto",
            fontSize: 11,
            color: C.textMuted,
            flexShrink: 0,
          }}
        >
          {timeAgo(comment.created_at, locale)}
        </span>
      </div>

      {/* Body */}
      <div style={{ padding: "12px 14px" }}>
        {parsed.type === "structured" ? (
          <StructuredBody parsed={parsed} />
        ) : (
          <div className="prose-comment">
            <ReactMarkdown remarkPlugins={[remarkBreaks]}>{comment.content}</ReactMarkdown>
          </div>
        )}
      </div>
    </div>
  );
}

export default CommentCard;
