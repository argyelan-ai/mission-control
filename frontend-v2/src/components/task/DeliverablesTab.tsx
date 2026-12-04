"use client";

/**
 * DeliverablesTab — screenshots / files an agent attached to a task.
 * Extracted from TaskDetailPanel (07/2026 redesign); AuthImage + Lightbox
 * live here because only deliverables render authenticated previews.
 */

import { useState, useEffect } from "react";
import { motion, AnimatePresence } from "framer-motion";
import { Image as ImageIcon, ImageOff, X, ZoomIn } from "lucide-react";
import { useTranslations } from "next-intl";
import { getToken } from "@/lib/api";
import { C, alpha } from "@/lib/colors";
import { DeliverableCard } from "./DeliverableCard";
import { BenchResultLink } from "./detail/BenchResultLink";
import type { TaskDeliverable } from "@/lib/types";

// ── Authenticated Image ──────────────────────────────────────────────────────

function AuthImage({
  src, alt, className, style, onError,
}: {
  src: string;
  alt: string;
  className?: string;
  style?: React.CSSProperties;
  onError?: () => void;
}) {
  const t = useTranslations("tasks");
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let active = true;
    let objectUrl: string | null = null;

    fetch(src, { headers: { Authorization: `Bearer ${getToken()}` } })
      .then((r) => {
        if (!r.ok) throw new Error(`${r.status}`);
        return r.blob();
      })
      .then((blob) => {
        if (!active) return;
        objectUrl = URL.createObjectURL(blob);
        setBlobUrl(objectUrl);
      })
      .catch(() => {
        if (!active) return;
        setFailed(true);
        onError?.();
      });

    return () => {
      active = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [src]);

  if (failed) {
    // A 404/500 used to leave an empty black tile behind — say so instead.
    return (
      <div
        className={className}
        style={{ ...style, background: "var(--color-bg-surface)", display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: 4 }}
      >
        <ImageOff size={16} style={{ color: C.textDim }} aria-hidden />
        <span className="text-[10px]" style={{ color: C.textMuted }}>{t("deliverableImageUnavailable")}</span>
      </div>
    );
  }
  if (!blobUrl) {
    return (
      <div
        className={className}
        style={{ ...style, background: "var(--color-bg-surface)", display: "flex", alignItems: "center", justifyContent: "center" }}
      >
        <div className="w-4 h-4 rounded-full border-2 border-t-transparent animate-spin" style={{ borderColor: alpha(C.accent, 0.25), borderTopColor: "transparent" }} />
      </div>
    );
  }

  return <img src={blobUrl} alt={alt} className={className} style={style} />;
}

// ── Image Lightbox ───────────────────────────────────────────────────────────

function ImageLightbox({
  src, alt, onClose,
}: { src: string; alt: string; onClose: () => void }) {
  const t = useTranslations("tasks.deliverables");
  return (
    <AnimatePresence>
      <motion.div
        key="lightbox"
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        exit={{ opacity: 0 }}
        transition={{ duration: 0.15 }}
        className="fixed inset-0 z-[200] flex items-center justify-center p-4"
        style={{ background: alpha(C.scrim, 0.88), backdropFilter: "blur(12px)" }}
        onClick={onClose}
      >
        <motion.div
          initial={{ scale: 0.92, opacity: 0 }}
          animate={{ scale: 1, opacity: 1 }}
          exit={{ scale: 0.92, opacity: 0 }}
          transition={{ duration: 0.2, ease: [0.16, 1, 0.3, 1] }}
          className="relative max-w-[90vw] max-h-[88vh]"
          onClick={(e) => e.stopPropagation()}
        >
          {/* Full-page screenshots are far taller than the viewport — show
              them at full width and let the operator scroll through the page
              instead of squeezing everything into 85vh. */}
          <div
            className="overflow-y-auto overflow-x-hidden rounded-xl"
            style={{ maxWidth: "90vw", maxHeight: "82vh", boxShadow: `0 0 60px ${alpha(C.shadow, 0.8)}` }}
          >
            <AuthImage src={src} alt={alt} className="block w-full h-auto" />
          </div>
          <button
            onClick={onClose}
            className="absolute top-2 right-2 flex items-center justify-center w-8 h-8 rounded-full cursor-pointer"
            style={{ background: alpha(C.scrim, 0.6), color: C.textPrimary, border: `1px solid ${C.borderActive}` }}
            aria-label={t("close")}
          >
            <X size={14} />
          </button>
          <div className="text-center mt-2 text-xs" style={{ color: C.textMuted }}>{alt}</div>
        </motion.div>
      </motion.div>
    </AnimatePresence>
  );
}

// ── Deliverables Tab ─────────────────────────────────────────────────────────

export function DeliverablesTab({
  deliverables,
  boardId,
  taskId,
  benchHref = null,
}: {
  deliverables: TaskDeliverable[];
  boardId: string;
  taskId: string;
  /** A bench run: its file is judged in the benchmark — say so on top. */
  benchHref?: string | null;
}) {
  const t = useTranslations("tasks");
  const [lightbox, setLightbox] = useState<{ src: string; alt: string } | null>(null);
  const bench = benchHref ? <BenchResultLink href={benchHref} testId="deliverables-bench-result" note /> : null;

  if (!deliverables.length) {
    return (
      <div className="flex flex-col items-center justify-center py-10 gap-2">
        {bench}
        <ImageIcon size={24} style={{ color: C.bgHover }} />
        <p className="text-sm" style={{ color: C.textMuted }}>{t("deliverables.empty")}</p>
      </div>
    );
  }

  // Deliverables listed with include_subtasks belong to a child task; the
  // backend only serves them under their own task id (404 otherwise).
  const imageUrl = (d: TaskDeliverable) =>
    `/api/v1/boards/${boardId}/tasks/${d.task_id || taskId}/deliverables/${d.id}/image`;

  const screenshots = deliverables.filter((d) => d.deliverable_type === "screenshot" && d.path);
  const others = deliverables.filter((d) => d.deliverable_type !== "screenshot" || !d.path);

  // Subtask count: when include_subtasks=true, how many come from children?
  const fromSubtasks = deliverables.filter((d) => (d.source_depth ?? 0) > 0).length;

  return (
    <div className="space-y-4">
      {bench}
      {fromSubtasks > 0 && (
        <div
          className="text-[10px] px-2.5 py-1.5 rounded-sm flex items-center gap-2"
          style={{
            background: C.accentSubtle,
            border: `1px solid ${C.borderAccent}`,
            color: C.accent,
          }}
        >
          <span>{t("deliverables.fromThisTask", { count: deliverables.length - fromSubtasks })}</span>
          <span style={{ color: C.textMuted }}>·</span>
          <span>{t("deliverables.fromSubtasks", { count: fromSubtasks })}</span>
        </div>
      )}

      {/* Screenshot grid */}
      {screenshots.length > 0 && (
        <div>
          <div
            className="text-[10px] font-semibold uppercase tracking-[0.07em] mb-2"
            style={{ color: C.textDim }}
          >
            {t("deliverables.screenshots", { count: screenshots.length })}
          </div>
          <div
            className="grid gap-2"
            style={{ gridTemplateColumns: "repeat(auto-fill, minmax(140px, 1fr))" }}
          >
            {screenshots.map((d, i) => (
              <motion.button
                key={d.id}
                initial={{ opacity: 0, y: 4 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ delay: i * 0.04, duration: 0.18, ease: "easeOut" }}
                className="group relative rounded-xl overflow-hidden cursor-pointer"
                style={{
                  aspectRatio: "16/10",
                  background: "var(--color-bg-surface)",
                  border: `1px solid ${C.border}`,
                }}
                onClick={() =>
                  setLightbox({
                    src: imageUrl(d),
                    alt: d.title,
                  })
                }
                onKeyDown={(e) => e.key === "Enter" && setLightbox({
                  src: imageUrl(d),
                  alt: d.title,
                })}
                aria-label={t("deliverableViewScreenshot", { title: d.title })}
              >
                <AuthImage
                  src={imageUrl(d)}
                  alt={d.title}
                  className="w-full h-full object-cover transition-transform duration-200 group-hover:scale-[1.03]"
                  style={{ objectPosition: "top" }}
                />
                {/* Hover overlay */}
                <div
                  className="absolute inset-0 flex items-center justify-center opacity-0 group-hover:opacity-100 transition-opacity duration-150 touch-visible"
                  style={{ background: alpha(C.scrim, 0.55) }}
                >
                  <ZoomIn size={18} style={{ color: "white" }} />
                </div>
                {/* Title tooltip */}
                <div
                  className="absolute bottom-0 left-0 right-0 px-2 py-1 text-[10px] truncate opacity-0 group-hover:opacity-100 transition-opacity duration-150 touch-visible"
                  style={{ background: `linear-gradient(to top, ${alpha(C.scrim, 0.8)}, transparent)`, color: C.textPrimary }}
                >
                  {d.title}
                </div>
              </motion.button>
            ))}
          </div>
        </div>
      )}

      {/* Other deliverables — expandable cards with preview */}
      {others.length > 0 && (
        <div className="space-y-1.5">
          {others.map((d) => (
            <DeliverableCard
              key={d.id}
              deliverable={d}
              boardId={boardId}
              taskId={d.task_id || taskId}
            />
          ))}
        </div>
      )}

      {/* Lightbox */}
      {lightbox && (
        <ImageLightbox src={lightbox.src} alt={lightbox.alt} onClose={() => setLightbox(null)} />
      )}
    </div>
  );
}

