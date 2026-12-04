"use client";

import { useEffect, useRef, useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { api } from "@/lib/api";
import { CommentCard } from "@/components/task/CommentCard";
import { ReflectionForm } from "@/components/task/ReflectionForm";
import type { Agent, Task } from "@/lib/types";
import { C, STATUS_TEXT, alpha } from "@/lib/colors";

interface TaskCommentsProps {
  task: Task;
  boardId: string;
  agents: Agent[];
  /** Every change (> 0) focuses the comment input — "Reply" on the state card. */
  focusSignal?: number;
}

export function TaskComments({ task, boardId, agents, focusSignal = 0 }: TaskCommentsProps) {
  const t = useTranslations("tasks.comment");
  const qc = useQueryClient();
  const inputRef = useRef<HTMLInputElement>(null);

  const agentMap = Object.fromEntries(
    agents.map((a) => [a.id, { name: a.name, emoji: a.emoji }])
  );

  const { data: comments } = useQuery({
    queryKey: ["task-comments", task.id],
    queryFn: () => api.tasks.comments.list(boardId, task.id),
  });

  const [newComment, setNewComment] = useState("");
  const [commentFilter, setCommentFilter] = useState<string>("all");
  const [newCommentType, setNewCommentType] = useState<string>("progress");

  useEffect(() => {
    if (focusSignal > 0) inputRef.current?.focus();
  }, [focusSignal]);

  const addCommentMutation = useMutation({
    mutationFn: ({ content, type }: { content: string; type: string }) =>
      api.tasks.comments.create(boardId, task.id, content, type),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["task-comments", task.id] });
      setNewComment("");
    },
  });

  const typeColors: Record<string, string> = {
    progress: C.online,
    blocker: C.error,
    feedback: C.warning,
    resolution: C.online,
    reflection: STATUS_TEXT.info,
  };

  return (
    <div className="space-y-3">
      {/* Filter pills */}
      {comments && comments.length > 1 && (
        <div className="flex gap-1 flex-wrap">
          {["all", "progress", "blocker", "feedback", "resolution", "reflection"].map((f) => (
            <button
              key={f}
              onClick={() => setCommentFilter(f)}
              className="text-[10px] px-2 py-0.5 rounded-sm font-mono capitalize transition-colors cursor-pointer"
              style={{
                backgroundColor: commentFilter === f ? C.accent : "var(--color-bg-surface)",
                color: commentFilter === f ? C.onAccent : C.textMuted,
                border: `1px solid ${commentFilter === f ? C.borderAccent : C.border}`,
              }}
            >
              {f === "all" ? t("filterAll", { count: comments.length }) : t(`type.${f}`)}
            </button>
          ))}
        </div>
      )}

      {/* Comment list */}
      <div className="space-y-2">
        {comments
          ?.filter((c) => commentFilter === "all" || c.comment_type === commentFilter)
          .map((c) => (
            <CommentCard key={c.id} comment={c} agentMap={agentMap} />
          ))}
      </div>

      {/* Comment input */}
      <div className="space-y-2">
        {/* Type selector */}
        <div className="flex gap-1">
          {["progress", "blocker", "feedback", "resolution", "reflection"].map((type) => {
            const isActive = newCommentType === type;
            const color = typeColors[type] ?? C.textMuted;
            return (
              <button
                key={type}
                onClick={() => setNewCommentType(type)}
                className="text-[10px] px-2 py-0.5 rounded-sm font-mono capitalize transition-colors cursor-pointer"
                style={{
                  backgroundColor: isActive ? alpha(color, 0.2) : "var(--color-bg-surface)",
                  color: isActive ? color : C.textMuted,
                  border: `1px solid ${isActive ? color : C.border}`,
                }}
              >
                {t(`type.${type}`)}
              </button>
            );
          })}
        </div>

        {/* Input: reflection form or plain free text */}
        {newCommentType === "reflection" ? (
          <ReflectionForm
            isSubmitting={addCommentMutation.isPending}
            onSubmit={(content) =>
              addCommentMutation.mutate({ content, type: "reflection" })
            }
          />
        ) : (
          <div className="flex gap-2">
            <input
              value={newComment}
              onChange={(e) => setNewComment(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey && newComment.trim()) {
                  addCommentMutation.mutate({
                    content: newComment.trim(),
                    type: newCommentType,
                  });
                }
              }}
              placeholder={
                newCommentType === "blocker"
                  ? t("placeholderBlocker")
                  : newCommentType === "feedback"
                  ? t("placeholderFeedback")
                  : t("placeholderProgress")
              }
              aria-label={t("inputAria")}
              ref={inputRef}
              data-comment-input
              className="flex-1 px-2.5 py-2 rounded-lg text-xs outline-none"
              style={{
                backgroundColor: "var(--color-bg-surface)",
                color: C.textPrimary,
                border: `1px solid ${C.border}`,
              }}
            />
          </div>
        )}
      </div>
    </div>
  );
}
